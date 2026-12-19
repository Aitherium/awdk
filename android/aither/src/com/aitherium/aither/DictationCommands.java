package com.aitherium.aither;

import java.util.Arrays;
import java.util.HashMap;
import java.util.HashSet;
import java.util.Locale;
import java.util.Map;
import java.util.Set;
import java.util.regex.Matcher;
import java.util.regex.Pattern;

/**
 * Pure Java 11 voice dictation parser, AitherOS lexicon normalizer, and voice-editing
 * command engine — exact 1:1 parity with Linux {@code awnix-dictate} and Windows
 * {@code win-input-bridge.cjs}. Zero Android imports so {@code test/DictationCommandsCheck.java}
 * runs directly on the desktop JDK.
 */
final class DictationCommands {

    enum Kind {
        EMPTY,
        KEY,
        DELETE_LAST_SENTENCE,
        REPLACE_ALL,
        EDIT_REPLACE,
        AI_REWRITE,
        TEXT
    }

    static final class Action {
        final Kind kind;
        final String text;
        final String secondary;
        final boolean pressEnter;

        Action(Kind kind, String text, String secondary, boolean pressEnter) {
            this.kind = kind;
            this.text = text == null ? "" : text;
            this.secondary = secondary == null ? "" : secondary;
            this.pressEnter = pressEnter;
        }
    }

    private static final Object[][] SPOKEN_PUNCT = {
        {Pattern.compile("\\bnew\\s+paragraph\\b", Pattern.CASE_INSENSITIVE), "\n\n"},
        {Pattern.compile("\\bnew\\s+line\\b", Pattern.CASE_INSENSITIVE), "\n"},
        {Pattern.compile("\\bquestion\\s+mark\\b", Pattern.CASE_INSENSITIVE), "?"},
        {Pattern.compile("\\bexclamation\\s+(?:mark|point)\\b", Pattern.CASE_INSENSITIVE), "!"},
        {Pattern.compile("\\bsemi[\\s-]?colon\\b", Pattern.CASE_INSENSITIVE), ";"},
        {Pattern.compile("\\bcolon\\b", Pattern.CASE_INSENSITIVE), ":"},
        {Pattern.compile("\\bcomma\\b", Pattern.CASE_INSENSITIVE), ","},
        {Pattern.compile("\\bperiod\\b", Pattern.CASE_INSENSITIVE), "."},
    };

    private static final Object[][] LEXICON = {
        {Pattern.compile("\\b(?:ausil|auzel|aw\\s*zeal|a\\s*zeal|ozil|osel)\\b", Pattern.CASE_INSENSITIVE), "awzeal"},
        {Pattern.compile("(?<!awzeal-)\\b(?:awzeal[\\s-]+nitrous|ausil[\\s-]+nitrous|nitrous)\\b", Pattern.CASE_INSENSITIVE), "awzeal-nitrous"},
        {Pattern.compile("\\b(?:" + "ae" + "ther\\s*os|ether\\s*os)\\b", Pattern.CASE_INSENSITIVE), "AitherOS"},
        {Pattern.compile("\\b(?:" + "ae" + "ther\\s*zero)\\b", Pattern.CASE_INSENSITIVE), "AitherZero"},
        {Pattern.compile("\\b(?:" + "ae" + "therium|eigh-?therium)\\b", Pattern.CASE_INSENSITIVE), "Aitherium"},
        {Pattern.compile("\\b(?:" + "ae" + "ther)\\b", Pattern.CASE_INSENSITIVE), "Aither"},
        {Pattern.compile("\\b(?:on\\s*nix|awn\\s*ix|aw\\s*nix|onix)\\b", Pattern.CASE_INSENSITIVE), "awnix"},
        {Pattern.compile("\\b(?:aw\\s*desk)\\b", Pattern.CASE_INSENSITIVE), "awdesk"},
        {Pattern.compile("\\b(?:aw\\s*copilot|aw\\s*co-?pilot)\\b", Pattern.CASE_INSENSITIVE), "awcopilot"},
        {Pattern.compile("\\b(?:aw\\s*git)\\b", Pattern.CASE_INSENSITIVE), "awgit"},
        {Pattern.compile("\\b(?:aw\\s*rise)\\b", Pattern.CASE_INSENSITIVE), "awrise"},
        {Pattern.compile("\\b(?:aw\\s*sh)\\b", Pattern.CASE_INSENSITIVE), "awsh"},
        {Pattern.compile("\\b(?:komodo)\\b", Pattern.CASE_INSENSITIVE), "Kimodo"},
        {Pattern.compile("\\b(?:like\\s*and)\\b", Pattern.CASE_INSENSITIVE), "and"},
    };

    private static final Set<String> HALLUCINATIONS = new HashSet<>(Arrays.asList(
        "thank you", "thank you.", "thanks.", "thanks for watching.", "thanks for watching!",
        "you", "you.", "bye.", "bye", "bye-bye.", "okay.", "ok.", "uh", "um", "hmm",
        "...", ".", ",", "subtitles by the amara.org community", "mbc news"
    ));

    private static final Map<String, String> SIMPLE_KEYS = new HashMap<>();
    static {
        SIMPLE_KEYS.put("press enter", "enter");
        SIMPLE_KEYS.put("hit enter", "enter");
        SIMPLE_KEYS.put("send it", "enter");
        SIMPLE_KEYS.put("send message", "enter");
        SIMPLE_KEYS.put("backspace", "backspace");
        SIMPLE_KEYS.put("delete that", "backspace");
        SIMPLE_KEYS.put("undo", "undo");
        SIMPLE_KEYS.put("undo that", "undo");
        SIMPLE_KEYS.put("redo", "redo");
        SIMPLE_KEYS.put("redo that", "redo");
        SIMPLE_KEYS.put("select all", "select_all");
        SIMPLE_KEYS.put("copy that", "copy");
        SIMPLE_KEYS.put("copy", "copy");
        SIMPLE_KEYS.put("paste that", "paste");
        SIMPLE_KEYS.put("paste", "paste");
        SIMPLE_KEYS.put("escape", "escape");
        SIMPLE_KEYS.put("cancel", "escape");
        SIMPLE_KEYS.put("press tab", "tab");
        SIMPLE_KEYS.put("tab", "tab");
    }

    private static final Pattern WAKE_PREFIX = Pattern.compile(
        "^(?:hey(?:\\s+aither)?|aither|ok\\s+aither)[,\\s]+", Pattern.CASE_INSENSITIVE);
    private static final Pattern DELETE_LAST_SENTENCE_RE = Pattern.compile(
        "^(?:delete|remove|erase)\\s+(?:the\\s+)?last\\s+sentence$", Pattern.CASE_INSENSITIVE);
    private static final Pattern REPLACE_ALL_RE = Pattern.compile(
        "^(?:select\\s+all(?:\\s+(?:of\\s+)?(?:that|the)\\s+text)?\\s*(?:and\\s+)?replace(?:\\s+it)?\\s+with"
        + "|replace\\s+(?:all|everything)(?:\\s+text)?\\s+with"
        + "|clear(?:\\s+all)?\\s+and\\s+(?:type|write|put))\\s+(.+)$", Pattern.CASE_INSENSITIVE);
    private static final Pattern EDIT_REPLACE_RE = Pattern.compile(
        "^(?:replace|change)\\s+[\"\u201c']?(.+?)[\"\u201d']?\\s+(?:with|to)\\s+[\"\u201c']?(.+?)[\"\u201d']?[.!?]*$",
        Pattern.CASE_INSENSITIVE);
    private static final Pattern AI_REWRITE_RE = Pattern.compile(
        "^(?:ai\\s+rewrite|rewrite\\s+(?:that|this|all)(?:\\s+to)?|polish\\s+(?:that|this))\\s*(.*)$",
        Pattern.CASE_INSENSITIVE);
    private static final Pattern TRAILING_ENTER_RE = Pattern.compile(
        "^(.*?)[,\\s]+(?:and\\s+)?(?:press\\s+enter|hit\\s+enter|send\\s+it)[.!?]*$",
        Pattern.CASE_INSENSITIVE);
    private static final Pattern MISSING_PUNCT_SPACE = Pattern.compile("([a-z])([.!?])([A-Z])");
    private static final Pattern SPACE_BEFORE_PUNCT = Pattern.compile("\\s+([,.;:!?])");
    private static final Pattern MULTI_SPACE = Pattern.compile("[ \\t]{2,}");

    private DictationCommands() {}

    static boolean isHallucination(String raw) {
        if (raw == null) return true;
        String clean = raw.trim().toLowerCase(Locale.ROOT);
        return clean.isEmpty() || HALLUCINATIONS.contains(clean);
    }

    static String applyLexiconAndSpacing(String raw) {
        if (raw == null) return "";
        String s = raw.trim();
        if (s.isEmpty()) return "";
        for (Object[] rule : SPOKEN_PUNCT) {
            s = ((Pattern) rule[0]).matcher(s).replaceAll((String) rule[1]);
        }
        for (Object[] rule : LEXICON) {
            s = ((Pattern) rule[0]).matcher(s).replaceAll((String) rule[1]);
        }
        s = MISSING_PUNCT_SPACE.matcher(s).replaceAll("$1$2 $3");
        s = SPACE_BEFORE_PUNCT.matcher(s).replaceAll("$1");
        s = MULTI_SPACE.matcher(s).replaceAll(" ");
        return s.trim();
    }

    static Action parse(String raw) {
        if (isHallucination(raw)) return new Action(Kind.EMPTY, "", "", false);
        String original = raw.trim();
        String stripped = WAKE_PREFIX.matcher(original).replaceFirst("").trim();
        String norm = stripped.toLowerCase(Locale.ROOT).replaceAll("[.!?]+$", "").trim();

        String simpleKey = SIMPLE_KEYS.get(norm);
        if (simpleKey != null) {
            return new Action(Kind.KEY, simpleKey, "", false);
        }
        if (DELETE_LAST_SENTENCE_RE.matcher(norm).matches()) {
            return new Action(Kind.DELETE_LAST_SENTENCE, "", "", false);
        }
        Matcher m = REPLACE_ALL_RE.matcher(stripped);
        if (m.matches() && !m.group(1).trim().isEmpty()) {
            return new Action(Kind.REPLACE_ALL, applyLexiconAndSpacing(m.group(1)), "", false);
        }
        m = EDIT_REPLACE_RE.matcher(stripped);
        if (m.matches() && !m.group(1).trim().isEmpty() && !m.group(2).trim().isEmpty()) {
            return new Action(
                Kind.EDIT_REPLACE,
                applyLexiconAndSpacing(m.group(1)),
                applyLexiconAndSpacing(m.group(2)),
                false
            );
        }
        m = AI_REWRITE_RE.matcher(stripped);
        if (m.matches()) {
            String instr = m.group(1).trim();
            if (instr.isEmpty()) instr = "Fix grammar, punctuation, and clarity.";
            return new Action(Kind.AI_REWRITE, instr, "", false);
        }

        boolean pressEnter = false;
        String body = original;
        Matcher tail = TRAILING_ENTER_RE.matcher(body);
        if (tail.matches() && !tail.group(1).trim().isEmpty()) {
            body = tail.group(1).trim();
            pressEnter = true;
        }
        String cleaned = applyLexiconAndSpacing(body);
        if (isHallucination(cleaned)) return new Action(Kind.EMPTY, "", "", false);
        return new Action(Kind.TEXT, cleaned, "", pressEnter);
    }

    static String deleteLastSentence(String existing) {
        if (existing == null) return "";
        String s = existing.replaceAll("\\s+$", "");
        if (s.isEmpty()) return "";
        String trimmed = s.replaceAll("[.!?]+$", "");
        int lastBoundary = -1;
        for (int i = trimmed.length() - 1; i >= 0; i--) {
            char c = trimmed.charAt(i);
            if (c == '.' || c == '!' || c == '?' || c == '\n') {
                lastBoundary = i;
                break;
            }
        }
        return lastBoundary >= 0 ? trimmed.substring(0, lastBoundary + 1).replaceAll("\\s+$", "") : "";
    }

    static String applyExactReplace(String existing, String oldText, String newText) {
        if (existing == null || existing.isEmpty() || oldText == null || oldText.isEmpty()) return null;
        Pattern p = Pattern.compile(Pattern.quote(oldText), Pattern.CASE_INSENSITIVE);
        Matcher m = p.matcher(existing);
        if (!m.find()) return null;
        return m.replaceFirst(Matcher.quoteReplacement(newText == null ? "" : newText));
    }

    static String withAutoLeadingSpace(String existing, String addition) {
        if (addition == null || addition.isEmpty()) return existing == null ? "" : existing;
        if (existing == null || existing.isEmpty()) return addition;
        char last = existing.charAt(existing.length() - 1);
        char first = addition.charAt(0);
        boolean needSpace = !Character.isWhitespace(last)
                && !Character.isWhitespace(first)
                && ",.;:!?".indexOf(first) < 0;
        return needSpace ? existing + " " + addition : existing + addition;
    }
}
