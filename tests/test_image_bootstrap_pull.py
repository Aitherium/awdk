"""image_bootstrap pull: the model finder's "use it on my own ComfyUI / rented GPU" command.
Only https from civitai.com / huggingface.co, only .safetensors, only into models/<folder>/."""
import httpx
import pytest

from adk.toolpacks.image_bootstrap import pull as _pull


def _pull_module():
    return _pull


@pytest.fixture
def comfy(tmp_path):
    (tmp_path / "models").mkdir()
    return tmp_path


def test_pull_refuses_other_hosts_and_pickles(comfy):
    pull = _pull_module()
    assert "error" in pull.pull_model("http://huggingface.co/x.safetensors", comfy_dir=str(comfy))
    assert "error" in pull.pull_model("https://evil.example/x.safetensors", comfy_dir=str(comfy))

    def handler(request):
        return httpx.Response(200, content=b"x", headers={
            "content-disposition": 'attachment; filename="bad.ckpt"'})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = pull.pull_model("https://civitai.com/api/download/models/1", comfy_dir=str(comfy),
                          client=client)
    assert "not a .safetensors" in out["error"]
    assert not list((comfy / "models").rglob("*.ckpt"))


def test_pull_lands_in_the_customers_comfyui(comfy):
    pull = _pull_module()

    def handler(request):
        return httpx.Response(200, content=b"weights", headers={
            "content-disposition": 'attachment; filename="wc.safetensors"'})
    client = httpx.Client(transport=httpx.MockTransport(handler))
    out = pull.pull_model("https://civitai.com/api/download/models/2", folder="loras",
                          comfy_dir=str(comfy), client=client)
    assert out["ok"] and (comfy / "models" / "loras" / "wc.safetensors").read_bytes() == b"weights"


