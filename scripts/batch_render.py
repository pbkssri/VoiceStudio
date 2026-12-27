import glob
import os
import re
import subprocess
import tempfile
import time
import requests

BASE_URL = "http://127.0.0.1:3900"
API_KEY = os.environ.get("OMNIVOICE_API_KEY", "")
HEADERS = {"Authorization": f"Bearer {API_KEY}"} if API_KEY else {}

# Lightweight CPU-friendly engine ("omnivoice" or "kittentts")
TTS_MODEL = os.environ.get("VOICESTUDIO_MODEL", "omnivoice")
TTS_VOICE = os.environ.get("VOICESTUDIO_VOICE", "default")
ACCEPT_LICENSES = os.environ.get("VOICESTUDIO_ACCEPT_MODEL_LICENSES", "false").lower() == "true"
MAX_CHARS = 3800  # Safe margin below the 4,096-character endpoint cap


def wait_for_server(timeout_s: int = 300) -> None:
    deadline = time.time() + timeout_s
    while time.time() < deadline:
        try:
            r = requests.get(f"{BASE_URL}/v1/audio/voices", headers=HEADERS, timeout=5)
            if r.status_code == 200:
                print("VoiceStudio API is ready.")
                return
        except requests.RequestException:
            pass
        time.sleep(3)
    raise RuntimeError(f"VoiceStudio server did not become ready within {timeout_s}s.")


def resolve_repo_id(model_id: str) -> str:
    if "/" in model_id:
        return model_id
    r = requests.get(f"{BASE_URL}/engines", headers=HEADERS, timeout=15)
    if r.status_code == 200:
        data = r.json()
        print(f"Available engines response: {r.text[:300]}")
        tts_info = data.get("tts", {})
        if tts_info.get("active") == model_id and tts_info.get("active_model"):
            return tts_info["active_model"]
        for backend in tts_info.get("backends", []):
            if backend.get("id") == model_id and backend.get("model_id"):
                return backend["model_id"]
    if model_id.lower() == "omnivoice":
        return "k2-fsa/OmniVoice"
    return model_id


def accept_model_licenses(models: list[dict]) -> None:
    for entry in models:
        repo_id = entry.get("repo_id")
        fingerprint = entry.get("fingerprint")
        if not repo_id or not fingerprint:
            print(f"Skipping incomplete license entry: {entry}")
            continue
        resp = requests.post(
            f"{BASE_URL}/models/licenses/accept",
            headers=HEADERS,
            json={
                "repo_id": repo_id,
                "fingerprint": fingerprint,
                "accepted": True,
            },
            timeout=30,
        )
        print(f"License accept ({repo_id}): {resp.status_code} {resp.text[:300]}")
        resp.raise_for_status()


def ensure_model_installed(model_id: str) -> None:
    repo_id = resolve_repo_id(model_id)
    print(f"Installing/verifying model repo_id: {repo_id}")
    install_resp = requests.post(
        f"{BASE_URL}/models/install",
        headers=HEADERS,
        json={"repo_id": repo_id},
        timeout=600,
    )
    print(f"Model install status ({repo_id}): {install_resp.status_code} {install_resp.text[:300]}")


def chunk_text(text: str, max_chars: int = MAX_CHARS) -> list[str]:
    paragraphs = [p.strip() for p in text.splitlines() if p.strip()]
    chunks: list[str] = []
    current = ""

    for para in paragraphs:
        sentences = re.split(r"(?<=[.!?।])\s+", para)
        for sentence in sentences:
            if not sentence:
                continue
            if len(sentence) > max_chars:
                for i in range(0, len(sentence), max_chars):
                    part = sentence[i : i + max_chars]
                    if current:
                        chunks.append(current)
                        current = ""
                    chunks.append(part)
            elif len(current) + len(sentence) + 1 <= max_chars:
                current = f"{current} {sentence}".strip()
            else:
                chunks.append(current)
                current = sentence

    if current:
        chunks.append(current)
    return chunks


def render_chunk(text_chunk: str, out_mp3: str) -> None:
    payload = {
        "model": TTS_MODEL,
        "voice": TTS_VOICE,
        "input": text_chunk,
        "response_format": "mp3",
    }
    resp = requests.post(
        f"{BASE_URL}/v1/audio/speech",
        headers=HEADERS,
        json=payload,
        timeout=600,
    )

    if resp.status_code == 403 and ACCEPT_LICENSES:
        try:
            body = resp.json()
        except ValueError:
            body = {}
        detail = body.get("detail", body) if isinstance(body, dict) else {}
        code = detail.get("code") if isinstance(detail, dict) else None
        models = detail.get("models", []) if isinstance(detail, dict) else []
        if code == "model_licence_required" and models:
            print(f"Accepting {len(models)} required model licence(s)...")
            accept_model_licenses(models)
            resp = requests.post(
                f"{BASE_URL}/v1/audio/speech",
                headers=HEADERS,
                json=payload,
                timeout=600,
            )

    if resp.status_code >= 400:
        print(f"Speech API error ({resp.status_code}): {resp.text[:500]}")
    resp.raise_for_status()
    with open(out_mp3, "wb") as f:
        f.write(resp.content)


def render_script(txt_path: str, final_mp3: str) -> None:
    with open(txt_path, "r", encoding="utf-8") as f:
        raw_text = f.read().strip()

    if not raw_text:
        print(f"Skipping empty file: {txt_path}")
        return

    chunks = chunk_text(raw_text)
    print(f"Rendering {txt_path} -> {final_mp3} ({len(chunks)} chunk(s))")

    with tempfile.TemporaryDirectory() as tmpdir:
        chunk_files = []
        for idx, chunk in enumerate(chunks):
            chunk_path = os.path.join(tmpdir, f"part_{idx:03d}.mp3")
            render_chunk(chunk, chunk_path)
            chunk_files.append(chunk_path)

        if len(chunk_files) == 1:
            os.replace(chunk_files[0], final_mp3)
        else:
            concat_list = os.path.join(tmpdir, "files.txt")
            with open(concat_list, "w", encoding="utf-8") as cf:
                for path in chunk_files:
                    cf.write(f"file '{path}'\n")
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-f",
                    "concat",
                    "-safe",
                    "0",
                    "-i",
                    concat_list,
                    "-c",
                    "copy",
                    final_mp3,
                ],
                check=True,
            )


def main() -> None:
    os.makedirs("topics", exist_ok=True)
    os.makedirs("rendered_audio", exist_ok=True)

    txt_files = sorted(glob.glob("topics/*.txt"))
    pending = []
    for txt_path in txt_files:
        slug = os.path.splitext(os.path.basename(txt_path))[0]
        out_path = os.path.join("rendered_audio", f"{slug}.mp3")
        if not os.path.exists(out_path):
            pending.append((txt_path, out_path))

    if not pending:
        print("No new topics/*.txt files to render.")
        return

    wait_for_server()
    ensure_model_installed(TTS_MODEL)

    for txt_path, out_path in pending:
        render_script(txt_path, out_path)


if __name__ == "__main__":
    main()
