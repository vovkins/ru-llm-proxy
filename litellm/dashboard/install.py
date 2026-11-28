"""Install the local React card into a pinned, offline Next.js static export.

Only the expanded guardrail card is customized. Keep all routing, Auth, React
and the generic response component from the release. Refuse unknown release
assets instead of silently shipping a stock or incompatible dashboard.
"""
from hashlib import sha256
from importlib.util import find_spec
from pathlib import Path


RELEASES = {
    "1.98.0": {
        "chunk": "2cje6va15a1ws.js",
        "sha256": "6052f97471baf375d6080941fbf79f8d398f6665083fc4fff4e127052a7c98fa",
        "before": "ey=({response:e})=>",
        "raw_component": "ey",
        "provider": "u",
        "mask": 'o>0&&(0,s.jsxs)("div",{className:"mt-3",children:[(0,s.jsx)("h5",{className:"text-sm font-medium text-gray-700 mb-2",children:"Masked Entities"})',
        "raw": 'u&&!en.has(u)&&p&&(0,s.jsx)(ey,{response:p})',
    },
    "1.111.0": {
        "chunk": "2ha5lboj1p7fu.js",
        "sha256": "275bd75d7ffe6cb6e1144254002baa691ff5298592e1bf8246242e80d4168987",
        "before": "eD=({response:e})=>",
        "raw_component": "eD",
        "provider": "j",
        "mask": 'u>0&&(0,s.jsxs)("div",{className:"mt-3"',
        "raw": 'j&&!ey.has(j)&&v&&(0,s.jsx)(eD,{response:v})',
    },
}


def install(out):
    for release, config in RELEASES.items():
        chunk = out / "_next/static/chunks" / config["chunk"]
        if chunk.exists():
            break
    else:
        raise ValueError("No supported GuardrailViewer bundle; revalidate the LiteLLM version")
    original = chunk.read_bytes()
    if sha256(original).hexdigest() != config["sha256"]:
        raise ValueError(f"Unexpected GuardrailViewer bundle for LiteLLM {release}")
    source = original.decode()
    # Insert in the same module scope as the JSX runtime and raw-response component.
    card = Path(__file__).with_name("ru_guardrail_card.js").read_text()
    raw_component = config["raw_component"]
    provider = config["provider"]
    replacements = [
        (config["before"], f"ruCard=({card}),{config['before']}"),
        (config["mask"], f'"ru-llm-proxy"==={provider}?ruCard(e,s,{raw_component}):'
         + config["mask"]),
        (config["raw"], '"ru-llm-proxy"!==' + provider + "&&" + config["raw"]),
    ]
    for old, new in replacements:
        if source.count(old) != 1:
            raise ValueError(f"GuardrailViewer integration point is missing or ambiguous for LiteLLM {release}")
        source = source.replace(old, new)
    updated = chunk.with_name(f"ru-card-{sha256(source.encode()).hexdigest()[:16]}.js")
    updated.write_text(source)
    # Next references this shared chunk from HTML and flight payloads for
    # Logs, Guardrails Monitor and Tool Policies. Use a new cache key in all.
    for ext in ("*.html", "*.txt"):
        for path in out.rglob(ext):
            data = path.read_bytes()
            if chunk.name.encode() in data:
                path.write_bytes(data.replace(chunk.name.encode(), updated.name.encode()))


if __name__ == "__main__":
    packaged = Path(find_spec("litellm").origin).parent / "proxy/_experimental/out"
    install(packaged)
    # LiteLLM 1.111's non-root image serves a pre-populated runtime copy.
    # Patch it too, otherwise the browser keeps loading the stock chunk even
    # though the packaged files were updated correctly.
    runtime = Path("/var/lib/litellm/ui")
    if runtime.is_dir() and runtime != packaged:
        install(runtime)
