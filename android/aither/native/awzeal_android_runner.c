/* awzeal_android_runner.c — Standalone ARM64 runner + loopback OpenAI HTTP server for libawzeal_bonsai.so.
 *
 * Runs AitherBits-4B-v3-Omni (PTQ2_A32), AitherBits-4B-v2 (PTQ1_0), AitherCore-3B (PTQ2_A32 / Mixed),
 * and Bonsai Q1_0 models natively on Android arm64-v8a with 1.58-bit Hadamard TurboQuant KV cache (tq2).
 *
 * Zero external dependencies: standard C11 + POSIX sockets/mmap/pthreads/dlfcn.
 * Shipped in APK/AAB as jniLibs/arm64-v8a/libawzealrunner.so (Android W^X allows exec only from nativeLibraryDir)
 * alongside jniLibs/arm64-v8a/libawzeal_bonsai.so.
 *
 * CLI mode:
 *   libawzealrunner.so --model model.gguf --prompt "Hello" [--kv-quant tq2|fp16] [--ctx 2048] [--threads 4]
 *
 * Loopback server mode (for LlmService + LocalProxy):
 *   libawzealrunner.so --model model.gguf --host 127.0.0.1 --port 18486 --api-key <key> \
 *                      --alias aitherbits-4b-v3-omni --ctx 2048 --threads 4 --kv-quant tq2
 */
#define _GNU_SOURCE
#include <arpa/inet.h>
#include <dlfcn.h>
#include <errno.h>
#include <fcntl.h>
#include <netinet/in.h>
#include <pthread.h>
#include <signal.h>
#include <stdatomic.h>
#include <stdint.h>
#include <stdio.h>
#include <stdlib.h>
#include <string.h>
#include <sys/mman.h>
#include <sys/socket.h>
#include <sys/stat.h>
#include <time.h>
#include <unistd.h>

#include "bonsai.h"

typedef int64_t (*fn_bz_init)(const uint8_t *, uint64_t, uint8_t *, uint64_t, int64_t);
typedef void    (*fn_bz_set_kv_quant)(int);
typedef int     (*fn_bz_get_kv_quant)(void);
typedef int64_t (*fn_bz_reset)(void);
typedef int64_t (*fn_bz_stat)(int64_t);
typedef int64_t (*fn_bz_threads)(int64_t);
typedef int64_t (*fn_bz_worker)(int64_t);
typedef int64_t (*fn_bz_chat_ids)(const uint8_t *, int64_t, int32_t *, int64_t);
typedef float  *(*fn_bz_eval)(const int32_t *, int64_t, int64_t, int64_t);
typedef int64_t (*fn_bz_argmax)(const float *);
typedef int64_t (*fn_bz_piece)(int64_t, uint8_t *, int64_t);
typedef int64_t (*fn_bz_token_id)(const char *);

struct bz_api {
    fn_bz_init         init;
    fn_bz_set_kv_quant set_kv_quant;
    fn_bz_get_kv_quant get_kv_quant;
    fn_bz_reset        reset;
    fn_bz_stat         stat;
    fn_bz_threads      threads;
    fn_bz_worker       worker;
    fn_bz_chat_ids     chat_ids;
    fn_bz_eval         eval;
    fn_bz_argmax       argmax;
    fn_bz_piece        piece;
    fn_bz_token_id     token_id;
};

static struct bz_api g_bz;
static atomic_int g_stop = 0;
static int g_listen_fd = -1;
static pthread_mutex_t g_infer_mu = PTHREAD_MUTEX_INITIALIZER;

static void on_signal(int sig) {
    (void)sig;
    atomic_store(&g_stop, 1);
    if (g_listen_fd >= 0) {
        shutdown(g_listen_fd, SHUT_RDWR);
        close(g_listen_fd);
        g_listen_fd = -1;
    }
}

static void *worker_entry(void *arg) {
    int64_t tid = (int64_t)(intptr_t)arg;
    while (!atomic_load_explicit(&g_stop, memory_order_relaxed)) {
        g_bz.worker(tid);
    }
    return NULL;
}

static double now_s(void) {
    struct timespec ts;
    clock_gettime(CLOCK_MONOTONIC, &ts);
    return (double)ts.tv_sec + (double)ts.tv_nsec * 1e-9;
}

static int ct_equals(const char *a, const char *b) {
    size_t la = strlen(a), lb = strlen(b);
    unsigned char diff = (unsigned char)(la != lb);
    size_t n = la < lb ? la : lb;
    for (size_t i = 0; i < n; i++) {
        diff |= (unsigned char)(a[i] ^ b[i]);
    }
    return diff == 0;
}

static int load_api(void *handle) {
#define LOAD_SYM(field, sym, type) do { \
    g_bz.field = (type)dlsym(handle, #sym); \
    if (!g_bz.field) { fprintf(stderr, "awzealrunner: missing symbol %s\n", #sym); return -1; } \
} while (0)
    LOAD_SYM(init,         bz_init,         fn_bz_init);
    LOAD_SYM(set_kv_quant, bz_set_kv_quant, fn_bz_set_kv_quant);
    LOAD_SYM(get_kv_quant, bz_get_kv_quant, fn_bz_get_kv_quant);
    LOAD_SYM(reset,        bz_reset,        fn_bz_reset);
    LOAD_SYM(stat,         bz_stat,         fn_bz_stat);
    LOAD_SYM(threads,      bz_threads,      fn_bz_threads);
    LOAD_SYM(worker,       bz_worker,       fn_bz_worker);
    LOAD_SYM(chat_ids,     bz_chat_ids,     fn_bz_chat_ids);
    LOAD_SYM(eval,         bz_eval,         fn_bz_eval);
    LOAD_SYM(argmax,       bz_argmax,       fn_bz_argmax);
    LOAD_SYM(piece,        bz_piece,        fn_bz_piece);
    LOAD_SYM(token_id,     bz_token_id,     fn_bz_token_id);
#undef LOAD_SYM
    return 0;
}

static void resolve_default_lib(const char *argv0, char *out, size_t cap) {
    const char *slash = argv0 ? strrchr(argv0, '/') : NULL;
    if (slash) {
        size_t dir_len = (size_t)(slash - argv0);
        if (dir_len + 1 + strlen("libawzeal_bonsai.so") + 1 < cap) {
            memcpy(out, argv0, dir_len);
            out[dir_len] = '/';
            strcpy(out + dir_len + 1, "libawzeal_bonsai.so");
            return;
        }
    }
    snprintf(out, cap, "libawzeal_bonsai.so");
}

/* Minimal JSON string escape into dynamically grown buffer. */
struct strbuf {
    char  *data;
    size_t len;
    size_t cap;
};

static int sb_reserve(struct strbuf *sb, size_t extra) {
    if (sb->len + extra + 1 <= sb->cap) return 0;
    size_t ncap = sb->cap ? sb->cap * 2 : 512;
    while (ncap < sb->len + extra + 1) ncap *= 2;
    char *p = (char *)realloc(sb->data, ncap);
    if (!p) return -1;
    sb->data = p;
    sb->cap = ncap;
    return 0;
}

static int sb_append(struct strbuf *sb, const char *s, size_t n) {
    if (sb_reserve(sb, n) != 0) return -1;
    memcpy(sb->data + sb->len, s, n);
    sb->len += n;
    sb->data[sb->len] = '\0';
    return 0;
}

static int sb_append_cstr(struct strbuf *sb, const char *s) {
    return sb_append(sb, s, strlen(s));
}

static int sb_append_json_escaped(struct strbuf *sb, const uint8_t *s, size_t n) {
    for (size_t i = 0; i < n; i++) {
        unsigned char c = s[i];
        char esc[8];
        if (c == '"')       { if (sb_append(sb, "\\\"", 2)) return -1; }
        else if (c == '\\') { if (sb_append(sb, "\\\\", 2)) return -1; }
        else if (c == '\n') { if (sb_append(sb, "\\n", 2)) return -1; }
        else if (c == '\r') { if (sb_append(sb, "\\r", 2)) return -1; }
        else if (c == '\t') { if (sb_append(sb, "\\t", 2)) return -1; }
        else if (c < 0x20)  {
            int k = snprintf(esc, sizeof(esc), "\\u%04x", (unsigned int)c);
            if (sb_append(sb, esc, (size_t)k)) return -1;
        } else {
            if (sb_append(sb, (const char *)&c, 1)) return -1;
        }
    }
    return 0;
}

static int write_all(int fd, const void *buf, size_t n) {
    const uint8_t *p = (const uint8_t *)buf;
    size_t off = 0;
    while (off < n) {
        ssize_t w = write(fd, p + off, n - off);
        if (w <= 0) {
            if (w < 0 && errno == EINTR) continue;
            return -1;
        }
        off += (size_t)w;
    }
    return 0;
}

static void send_json(int fd, int code, const char *status, const char *json) {
    size_t blen = strlen(json);
    char hdr[512];
    int hlen = snprintf(hdr, sizeof(hdr),
        "HTTP/1.1 %d %s\r\n"
        "Content-Type: application/json\r\n"
        "Content-Length: %zu\r\n"
        "Cache-Control: no-store\r\n"
        "Connection: close\r\n\r\n",
        code, status, blen);
    if (hlen > 0) {
        write_all(fd, hdr, (size_t)hlen);
        write_all(fd, json, blen);
    }
}

/* Extract the last `"content":"..."` string value from a JSON chat request. */
static int extract_last_content(const char *body, struct strbuf *out) {
    const char *p = body;
    const char *last_val = NULL;
    while ((p = strstr(p, "\"content\"")) != NULL) {
        p += 9;
        while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
        if (*p != ':') continue;
        p++;
        while (*p == ' ' || *p == '\t' || *p == '\r' || *p == '\n') p++;
        if (*p == '"') {
            last_val = p + 1;
        }
    }
    if (!last_val) return -1;
    p = last_val;
    while (*p && *p != '"') {
        if (*p == '\\' && p[1]) {
            p++;
            char c = *p;
            if (c == 'n') c = '\n';
            else if (c == 'r') c = '\r';
            else if (c == 't') c = '\t';
            if (sb_append(out, &c, 1)) return -1;
        } else {
            if (sb_append(out, p, 1)) return -1;
        }
        p++;
    }
    return out->len > 0 ? 0 : -1;
}

static int parse_int_field(const char *body, const char *key, int fallback) {
    const char *p = strstr(body, key);
    if (!p) return fallback;
    p += strlen(key);
    while (*p == ' ' || *p == '\t' || *p == ':') p++;
    int v = atoi(p);
    return v > 0 ? v : fallback;
}

static int parse_bool_field(const char *body, const char *key) {
    const char *p = strstr(body, key);
    if (!p) return 0;
    p += strlen(key);
    while (*p == ' ' || *p == '\t' || *p == ':') p++;
    return strncmp(p, "true", 4) == 0;
}

static int generate_reply(const char *prompt, int max_tokens, int think,
                          struct strbuf *out, int *out_prompt_toks, int *out_gen_toks) {
    static int32_t ids[8192];
    pthread_mutex_lock(&g_infer_mu);
    g_bz.reset();
    int64_t n = g_bz.chat_ids((const uint8_t *)prompt, think, ids, 8192);
    if (n <= 0) {
        pthread_mutex_unlock(&g_infer_mu);
        return -1;
    }
    int64_t eos1 = g_bz.token_id("<|im_end|>");
    int64_t eos2 = g_bz.token_id("<|endoftext|>");
    int64_t eos3 = g_bz.token_id("</s>");

    float *lg = NULL;
    int64_t pos = 0;
    while (pos < n) {
        int64_t chunk = (n - pos > BZ_TMAX) ? BZ_TMAX : (n - pos);
        lg = g_bz.eval(ids + pos, chunk, pos, pos + chunk == n);
        if (!lg && pos + chunk == n) {
            pthread_mutex_unlock(&g_infer_mu);
            return -2;
        }
        pos += chunk;
    }

    int32_t tok = (int32_t)g_bz.argmax(lg);
    int gen = 0;
    uint8_t pbuf[256];
    while (gen < max_tokens) {
        if (tok == eos1 || tok == eos2 || (eos3 >= 0 && tok == eos3)) break;
        int64_t plen = g_bz.piece(tok, pbuf, (int64_t)(sizeof(pbuf) - 1));
        if (plen > 0) {
            if (sb_append(out, (const char *)pbuf, (size_t)plen) != 0) {
                pthread_mutex_unlock(&g_infer_mu);
                return -3;
            }
        }
        gen++;
        if (gen >= max_tokens) break;
        lg = g_bz.eval(&tok, 1, pos, 1);
        if (!lg) break;
        pos++;
        tok = (int32_t)g_bz.argmax(lg);
    }
    pthread_mutex_unlock(&g_infer_mu);
    if (out_prompt_toks) *out_prompt_toks = (int)n;
    if (out_gen_toks) *out_gen_toks = gen;
    return 0;
}

static void handle_client(int fd, const char *api_key, const char *alias, int max_tokens_default, int think) {
    char req[65536];
    size_t got = 0;
    size_t header_end = 0;
    size_t content_len = 0;

    struct timeval tv = { .tv_sec = 30, .tv_usec = 0 };
    setsockopt(fd, SOL_SOCKET, SO_RCVTIMEO, &tv, sizeof(tv));
    setsockopt(fd, SOL_SOCKET, SO_SNDTIMEO, &tv, sizeof(tv));

    while (got < sizeof(req) - 1) {
        ssize_t r = read(fd, req + got, sizeof(req) - 1 - got);
        if (r <= 0) break;
        got += (size_t)r;
        req[got] = '\0';
        if (!header_end) {
            char *sep = strstr(req, "\r\n\r\n");
            if (sep) {
                header_end = (size_t)(sep - req) + 4;
                const char *cl = strcasestr(req, "\r\nContent-Length:");
                if (cl && cl < sep) content_len = (size_t)strtoul(cl + 17, NULL, 10);
            }
        }
        if (header_end && got >= header_end + content_len) break;
    }
    if (got == 0 || !header_end) return;

    char method[16] = {0}, path[256] = {0};
    if (sscanf(req, "%15s %255s", method, path) != 2) {
        send_json(fd, 400, "Bad Request", "{\"error\":\"bad request\"}");
        return;
    }

    if (strcmp(method, "GET") == 0 && strcmp(path, "/health") == 0) {
        char body[512];
        snprintf(body, sizeof(body),
            "{\"status\":\"ok\",\"engine\":\"awzeal-bonsai\",\"model\":\"%s\",\"kv_quant\":\"%s\",\"ctx\":%lld}",
            alias, g_bz.get_kv_quant() == 1 ? "tq2" : "fp16", (long long)g_bz.stat(1));
        send_json(fd, 200, "OK", body);
        return;
    }

    if (api_key && api_key[0]) {
        const char *auth = strcasestr(req, "\r\nAuthorization:");
        int ok = 0;
        if (auth && (size_t)(auth - req) < header_end) {
            auth += 16;
            while (*auth == ' ' || *auth == '\t') auth++;
            if (strncasecmp(auth, "Bearer ", 7) == 0) {
                auth += 7;
                const char *eol = strstr(auth, "\r\n");
                if (eol) {
                    size_t tlen = (size_t)(eol - auth);
                    char tok[256];
                    if (tlen < sizeof(tok)) {
                        memcpy(tok, auth, tlen);
                        tok[tlen] = '\0';
                        ok = ct_equals(tok, api_key);
                    }
                }
            }
        }
        if (!ok) {
            send_json(fd, 401, "Unauthorized", "{\"error\":\"unauthorized\"}");
            return;
        }
    }

    if (strcmp(method, "GET") == 0 && strcmp(path, "/v1/models") == 0) {
        char body[512];
        snprintf(body, sizeof(body),
            "{\"object\":\"list\",\"data\":[{\"id\":\"%s\",\"object\":\"model\",\"owned_by\":\"aitherium\"}]}",
            alias);
        send_json(fd, 200, "OK", body);
        return;
    }

    if (strcmp(method, "POST") == 0 && strcmp(path, "/v1/chat/completions") == 0) {
        const char *body = req + header_end;
        struct strbuf prompt = {0};
        if (extract_last_content(body, &prompt) != 0) {
            free(prompt.data);
            send_json(fd, 400, "Bad Request", "{\"error\":\"missing messages content\"}");
            return;
        }
        int max_toks = parse_int_field(body, "\"max_tokens\"", max_tokens_default);
        if (max_toks > 2048) max_toks = 2048;
        int stream = parse_bool_field(body, "\"stream\"");

        struct strbuf reply = {0};
        int ptoks = 0, gtoks = 0;
        int rc = generate_reply(prompt.data, max_toks, think, &reply, &ptoks, &gtoks);
        free(prompt.data);
        if (rc != 0) {
            free(reply.data);
            send_json(fd, 500, "Internal Server Error", "{\"error\":\"inference failed\"}");
            return;
        }

        struct strbuf esc = {0};
        sb_append_json_escaped(&esc, (const uint8_t *)(reply.data ? reply.data : ""), reply.len);
        free(reply.data);

        if (stream) {
            const char *sse_hdr =
                "HTTP/1.1 200 OK\r\n"
                "Content-Type: text/event-stream\r\n"
                "Cache-Control: no-cache\r\n"
                "Connection: close\r\n\r\n";
            write_all(fd, sse_hdr, strlen(sse_hdr));
            struct strbuf chunk = {0};
            sb_append_cstr(&chunk, "data: {\"id\":\"chatcmpl-awzeal\",\"object\":\"chat.completion.chunk\",\"model\":\"");
            sb_append_cstr(&chunk, alias);
            sb_append_cstr(&chunk, "\",\"choices\":[{\"index\":0,\"delta\":{\"role\":\"assistant\",\"content\":\"");
            sb_append(&chunk, esc.data ? esc.data : "", esc.len);
            sb_append_cstr(&chunk, "\"},\"finish_reason\":\"stop\"}]}\n\ndata: [DONE]\n\n");
            write_all(fd, chunk.data, chunk.len);
            free(chunk.data);
        } else {
            struct strbuf resp = {0};
            char tail[256];
            sb_append_cstr(&resp, "{\"id\":\"chatcmpl-awzeal\",\"object\":\"chat.completion\",\"model\":\"");
            sb_append_cstr(&resp, alias);
            sb_append_cstr(&resp, "\",\"choices\":[{\"index\":0,\"message\":{\"role\":\"assistant\",\"content\":\"");
            sb_append(&resp, esc.data ? esc.data : "", esc.len);
            snprintf(tail, sizeof(tail),
                "\"},\"finish_reason\":\"stop\"}],\"usage\":{\"prompt_tokens\":%d,\"completion_tokens\":%d,\"total_tokens\":%d}}",
                ptoks, gtoks, ptoks + gtoks);
            sb_append_cstr(&resp, tail);
            send_json(fd, 200, "OK", resp.data);
            free(resp.data);
        }
        free(esc.data);
        return;
    }

    send_json(fd, 404, "Not Found", "{\"error\":\"not found\"}");
}

static void usage(const char *prog) {
    fprintf(stderr,
        "Usage: %s --model <path.gguf> [options]\n"
        "  --lib <path>          Path to libawzeal_bonsai.so (default: alongside executable)\n"
        "  --model, -m <path>    GGUF model file (PTQ2_A32, PTQ1_0, Q8_0+PTQ2_A32, Q1_0)\n"
        "  --prompt <text>       Single-shot CLI prompt mode\n"
        "  --host <ip>           Server bind host (loopback only, default: 127.0.0.1)\n"
        "  --port <N>            Run loopback OpenAI-compatible HTTP server on port N\n"
        "  --api-key <key>       Require Authorization: Bearer <key> on /v1/*\n"
        "  --alias <id>          Model id reported in /health and /v1/* (default: aitherbits-4b-v3-omni)\n"
        "  --ctx, -c <N>         Context window size (default: 2048)\n"
        "  --threads, -t <N>     CPU worker threads (default: 4)\n"
        "  --max-tokens <N>      Max generated tokens (default: 256)\n"
        "  --arena-mb <N>        Host C arena in MiB (default: 384)\n"
        "  --kv-quant <tq2|fp16> CPU KV cache format (default: tq2 = 1.58-bit Hadamard TurboQuant)\n"
        "  --think               Enable model thinking tokens (default: off)\n",
        prog);
}

int main(int argc, char **argv) {
    char default_lib[512];
    resolve_default_lib(argc > 0 ? argv[0] : NULL, default_lib, sizeof(default_lib));

    const char *lib_path = default_lib;
    const char *model_path = NULL;
    const char *prompt = NULL;
    const char *host = "127.0.0.1";
    const char *api_key = "";
    const char *alias = "aitherbits-4b-v3-omni";
    int port = 0;
    int64_t ctx = 2048;
    int64_t threads = 4;
    int max_tokens = 256;
    int64_t arena_mb = 384;
    int kv_quant = 1; /* default tq2 on Android for ~8x KV RAM reduction */
    int think = 0;

    for (int i = 1; i < argc; i++) {
        if ((!strcmp(argv[i], "--model") || !strcmp(argv[i], "-m")) && i + 1 < argc) model_path = argv[++i];
        else if (!strcmp(argv[i], "--lib") && i + 1 < argc) lib_path = argv[++i];
        else if (!strcmp(argv[i], "--prompt") && i + 1 < argc) prompt = argv[++i];
        else if (!strcmp(argv[i], "--host") && i + 1 < argc) host = argv[++i];
        else if (!strcmp(argv[i], "--port") && i + 1 < argc) port = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--api-key") && i + 1 < argc) api_key = argv[++i];
        else if (!strcmp(argv[i], "--alias") && i + 1 < argc) alias = argv[++i];
        else if ((!strcmp(argv[i], "--ctx") || !strcmp(argv[i], "-c")) && i + 1 < argc) ctx = atoll(argv[++i]);
        else if ((!strcmp(argv[i], "--threads") || !strcmp(argv[i], "-t")) && i + 1 < argc) threads = atoll(argv[++i]);
        else if (!strcmp(argv[i], "--max-tokens") && i + 1 < argc) max_tokens = atoi(argv[++i]);
        else if (!strcmp(argv[i], "--arena-mb") && i + 1 < argc) arena_mb = atoll(argv[++i]);
        else if (!strcmp(argv[i], "--kv-quant") && i + 1 < argc) {
            const char *q = argv[++i];
            if (!strcmp(q, "tq2")) kv_quant = 1;
            else if (!strcmp(q, "fp16")) kv_quant = 0;
            else { fprintf(stderr, "awzealrunner: invalid --kv-quant '%s' (expected tq2|fp16)\n", q); return 2; }
        }
        else if (!strcmp(argv[i], "--think")) think = 1;
        else if (!strcmp(argv[i], "-h") || !strcmp(argv[i], "--help")) { usage(argv[0]); return 0; }
        else { fprintf(stderr, "awzealrunner: unknown arg: %s\n", argv[i]); usage(argv[0]); return 2; }
    }

    if (!model_path) {
        usage(argv[0]);
        return 2;
    }
    if (port > 0 && strcmp(host, "127.0.0.1") != 0) {
        fprintf(stderr, "awzealrunner: refused non-loopback bind host '%s'\n", host);
        return 2;
    }

    signal(SIGPIPE, SIG_IGN);
    signal(SIGINT, on_signal);
    signal(SIGTERM, on_signal);

    void *handle = dlopen(lib_path, RTLD_NOW | RTLD_LOCAL);
    if (!handle) {
        fprintf(stderr, "awzealrunner: dlopen(%s): %s\n", lib_path, dlerror());
        return 2;
    }
    if (load_api(handle) != 0) return 2;

    int fd = open(model_path, O_RDONLY);
    if (fd < 0) { perror("awzealrunner: open model"); return 2; }
    struct stat st;
    if (fstat(fd, &st) != 0 || st.st_size <= 0) { perror("awzealrunner: fstat model"); close(fd); return 2; }
    uint8_t *model = (uint8_t *)mmap(NULL, (size_t)st.st_size, PROT_READ, MAP_PRIVATE, fd, 0);
    close(fd);
    if (model == MAP_FAILED) { perror("awzealrunner: mmap model"); return 2; }

    uint64_t arena_sz = (uint64_t)arena_mb << 20;
    uint8_t *arena = (uint8_t *)mmap(NULL, arena_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
    if (arena == MAP_FAILED) { perror("awzealrunner: mmap arena"); return 2; }

    g_bz.set_kv_quant(kv_quant);
    double t0 = now_s();
    int64_t rc = g_bz.init(model, (uint64_t)st.st_size, arena, arena_sz, ctx);
    if (rc < 0) {
        int64_t needed = g_bz.stat(6);
        if (needed > (int64_t)arena_sz && needed <= (1024LL << 20)) {
            munmap(arena, arena_sz);
            arena_sz = (uint64_t)needed + (32ULL << 20);
            arena = (uint8_t *)mmap(NULL, arena_sz, PROT_READ | PROT_WRITE, MAP_PRIVATE | MAP_ANONYMOUS, -1, 0);
            if (arena != MAP_FAILED) {
                g_bz.set_kv_quant(kv_quant);
                rc = g_bz.init(model, (uint64_t)st.st_size, arena, arena_sz, ctx);
            }
        }
    }
    if (rc < 0) {
        fprintf(stderr, "awzealrunner: bz_init failed rc=%lld needed=%lld\n",
                (long long)rc, (long long)g_bz.stat(6));
        return 3;
    }

    if (threads < 1) threads = 1;
    if (threads > 16) threads = 16;
    pthread_t th[16];
    if (threads > 1) {
        g_bz.threads(threads);
        for (int64_t i = 1; i < threads; i++) {
            pthread_create(&th[i], NULL, worker_entry, (void *)(intptr_t)i);
        }
    }

    fprintf(stderr, "[awzealrunner] loaded %s in %.2fs vocab=%lld arena=%.1f MiB ctx=%lld kv_quant=%s threads=%lld\n",
            alias, now_s() - t0, (long long)g_bz.stat(3), g_bz.stat(2) / 1048576.0,
            (long long)g_bz.stat(1), g_bz.get_kv_quant() == 1 ? "tq2" : "fp16", (long long)threads);

    if (port > 0) {
        int sfd = socket(AF_INET, SOCK_STREAM, 0);
        if (sfd < 0) { perror("awzealrunner: socket"); return 4; }
        int one = 1;
        setsockopt(sfd, SOL_SOCKET, SO_REUSEADDR, &one, sizeof(one));
        struct sockaddr_in addr;
        memset(&addr, 0, sizeof(addr));
        addr.sin_family = AF_INET;
        addr.sin_port = htons((uint16_t)port);
        inet_pton(AF_INET, "127.0.0.1", &addr.sin_addr);
        if (bind(sfd, (struct sockaddr *)&addr, sizeof(addr)) != 0) {
            perror("awzealrunner: bind");
            close(sfd);
            return 4;
        }
        if (listen(sfd, 16) != 0) {
            perror("awzealrunner: listen");
            close(sfd);
            return 4;
        }
        g_listen_fd = sfd;
        fprintf(stderr, "[awzealrunner] serving loopback http://127.0.0.1:%d\n", port);
        while (!atomic_load(&g_stop)) {
            int cfd = accept(sfd, NULL, NULL);
            if (cfd < 0) {
                if (errno == EINTR) continue;
                break;
            }
            handle_client(cfd, api_key, alias, max_tokens, think);
            close(cfd);
        }
        if (g_listen_fd >= 0) close(g_listen_fd);
    } else {
        const char *q = prompt ? prompt : "What is the capital of France? Answer in one short sentence.";
        struct strbuf reply = {0};
        int ptoks = 0, gtoks = 0;
        double tg0 = now_s();
        int grc = generate_reply(q, max_tokens, think, &reply, &ptoks, &gtoks);
        double dt = now_s() - tg0;
        if (grc != 0) {
            fprintf(stderr, "awzealrunner: generation failed rc=%d\n", grc);
            free(reply.data);
            return 5;
        }
        if (reply.data && reply.len > 0) fwrite(reply.data, 1, reply.len, stdout);
        fputc('\n', stdout);
        fflush(stdout);
        fprintf(stderr, "[awzealrunner] prompt_tokens=%d gen_tokens=%d elapsed=%.3fs (%.1f tok/s)\n",
                ptoks, gtoks, dt, dt > 0.0 ? gtoks / dt : 0.0);
        free(reply.data);
    }

    atomic_store(&g_stop, 1);
    fflush(stdout);
    fflush(stderr);
    _exit(0);
}
