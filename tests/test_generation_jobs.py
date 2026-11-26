from __future__ import annotations

import io
import re
import time
from pathlib import Path

from fastapi.testclient import TestClient
from PIL import Image
import httpx
from openai import BadRequestError

from app.config import Settings
from app.image_processing import ColoringProcessor
from app.image_provider import GeneratedImage
from app.main import create_app
from app.prompting import build_color_preview_prompt, build_image_prompt
from app.schemas import GenerationRequest
from app.storage import Storage
from app.worker import GenerationWorker

def make_png_bytes(size: tuple[int, int] = (320, 420)) -> bytes:
    image = Image.new("RGB", size, "white")
    for x in range(40, size[0] - 40):
        image.putpixel((x, 80), (0, 0, 0))
        image.putpixel((x, size[1] - 80), (0, 0, 0))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


def make_color_png_bytes(size: tuple[int, int] = (320, 420)) -> bytes:
    image = Image.new("RGB", size, "white")
    for x in range(40, size[0] - 40):
        image.putpixel((x, 80), (255, 82, 82))
        image.putpixel((x, size[1] - 80), (82, 122, 255))
    output = io.BytesIO()
    image.save(output, format="PNG")
    return output.getvalue()


class FakeImageProvider:
    def __init__(self, content: bytes | None = None) -> None:
        self.content = content or make_png_bytes()
        self.color_content = make_color_png_bytes()
        self.generate_calls: list[tuple[str, str]] = []
        self.edit_calls: list[tuple[str, str]] = []
        self.models: list[str] = []

    def generate(self, prompt: str, orientation: str, model: str = "gpt-image-2") -> GeneratedImage:
        self.models.append(model)
        self.generate_calls.append((prompt, orientation))
        payload = self.color_content if "full-color" in prompt else self.content
        request_id = "req-test-123-color" if payload is self.color_content else "req-test-123"
        return GeneratedImage(payload, request_id=request_id)

    def edit(self, source_path: Path, prompt: str, orientation: str, model: str = "gpt-image-2") -> GeneratedImage:
        self.models.append(model)
        self.edit_calls.append((prompt, orientation))
        return GeneratedImage(self.content, request_id="req-test-123-edit")


def test_moderation_error_reports_stage_and_request_id() -> None:
    request = httpx.Request("POST", "https://api.openai.com/v1/images/generations")
    response = httpx.Response(400, request=request, headers={"x-request-id": "req-test"})
    error = BadRequestError("blocked", response=response, body={
        "code": "moderation_blocked", "moderation_details": {"moderation_stage": "output"},
    })
    message = GenerationWorker._friendly_error(error)
    assert "obrázok pri kontrole výstupu" in message
    assert "req-test" in message
    error.body = {"code": "moderation_blocked"}
    assert "Presný dôvod nie je známy" in GenerationWorker._friendly_error(error)


def make_settings(tmp_path: Path) -> Settings:
    return Settings(
        db_path=tmp_path / "app.db",
        colorings_dir=tmp_path / "colorings",
        openai_api_key="test-api-key",
    )


def valid_payload(*, mode: str = "line_art_direct") -> dict:
    return {
        "worlds": ["cars"],
        "characters": ["lightning-mcqueen", "mater"],
        "action": "racing",
        "custom_idea": "pretekajú po širokej ceste",
        "orientation": "landscape",
        "generation_mode": mode,
    }


def test_api_allows_second_generation_to_queue(tmp_path: Path) -> None:
    with TestClient(
        create_app(make_settings(tmp_path), image_provider=FakeImageProvider(), start_worker=False)
    ) as client:
        first = client.post("/api/generations", json=valid_payload())
        second = client.post("/api/generations", json=valid_payload())

    assert first.status_code == 202
    assert first.json()["status"] == "queued"
    assert second.status_code == 202
    assert second.json()["status"] == "queued"


def test_selected_model_is_used_by_worker_and_invalid_models_are_rejected(tmp_path: Path) -> None:
    provider = FakeImageProvider()
    app = create_app(make_settings(tmp_path), image_provider=provider, start_worker=False)
    with TestClient(app) as client:
        assert client.post("/api/generations", json=valid_payload() | {"image_model": "unknown"}).status_code == 422
        queued = client.post("/api/generations", json=valid_payload() | {"image_model": "gpt-image-1.5"})
        assert queued.status_code == 202
        assert app.state.services.worker.process_one()
        assert client.get(f"/api/generations/{queued.json()['id']}").json()["request"]["image_model"] == "gpt-image-1.5"
        assert provider.models == ["gpt-image-1.5"]


def test_queue_limit_and_password(tmp_path: Path) -> None:
    settings = Settings(db_path=tmp_path / "app.db", colorings_dir=tmp_path / "out", openai_api_key="test", app_password="secret")
    with TestClient(create_app(settings, image_provider=FakeImageProvider(), start_worker=False)) as client:
        assert client.get("/api/colorings").status_code == 401
        assert client.get("/api/colorings", auth=("user", "wrong")).status_code == 401
        for _ in range(20):
            assert client.post("/api/generations", json=valid_payload(), auth=("user", "secret")).status_code == 202
        assert client.post("/api/generations", json=valid_payload(), auth=("user", "secret")).status_code == 429


def test_recovered_job_reuses_saved_source(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    storage = Storage(settings.db_path)
    storage.init_db()
    request = GenerationRequest.model_validate(valid_payload())
    job = storage.create_generation(request, build_image_prompt(request))
    storage.claim_next_generation()
    settings.colorings_dir.mkdir()
    (settings.colorings_dir / f"{job['id']}-source.png").write_bytes(make_png_bytes())
    storage.recover_interrupted_generations()
    provider = FakeImageProvider()
    worker = GenerationWorker(storage=storage, image_provider=provider, colorings_dir=settings.colorings_dir)
    assert worker.process_one()
    assert storage.get_generation(job["id"])["status"] == "done"
    assert not provider.generate_calls


def test_multiple_pages_generate_one_pdf_and_reuse_completed_source(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    storage = Storage(settings.db_path)
    storage.init_db()
    payload = valid_payload(mode="color_first") | {"page_count": 2}
    request = GenerationRequest.model_validate(payload)
    job = storage.create_generation(request, build_color_preview_prompt(request))
    settings.colorings_dir.mkdir()
    (settings.colorings_dir / f"{job['id']}-source.png").write_bytes(make_color_png_bytes())
    provider = FakeImageProvider()
    worker = GenerationWorker(storage=storage, image_provider=provider, colorings_dir=settings.colorings_dir)
    assert worker.process_one()
    result = storage.get_generation(job["id"])
    assert result["status"] == "done" and result["completed_steps"] == 2
    assert len(provider.generate_calls) == 1
    assert not provider.edit_calls
    assert result["pdf_path"] is None
    assert len(re.findall(rb"/Type\s*/Page\b", Path(result["color_pdf_path"]).read_bytes())) == 2
    with TestClient(create_app(settings, image_provider=provider, start_worker=False)) as client:
        status = client.get(f"/api/generations/{job['id']}").json()
        assert len(status["pages"]) == 2
        assert client.get(status["pages"][1]["color_url"]).status_code == 200
        queued = client.post(f"/api/generations/{job['id']}/coloring?image_model=gpt-image-2.5-sunburst")
        assert queued.status_code == 202
        assert worker.process_one()
        converted = client.get(f"/api/generations/{queued.json()['id']}").json()
        assert len(provider.edit_calls) == 2
        assert provider.models == ["gpt-image-2", "gpt-image-2.5-sunburst", "gpt-image-2.5-sunburst"]
        assert len(provider.generate_calls) == 1
        assert len(re.findall(rb"/Type\s*/Page\b", client.get(converted["pdf_url"]).content)) == 2


def test_color_first_processes_edited_outlines_not_dark_color_source(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    storage = Storage(settings.db_path)
    storage.init_db()
    request = GenerationRequest.model_validate(valid_payload(mode="color_first"))
    job = storage.create_generation(request, build_color_preview_prompt(request))
    provider = FakeImageProvider()
    dark_image = io.BytesIO()
    Image.new("RGB", (320, 420), (0, 0, 100)).save(dark_image, format="PNG")
    provider.color_content = dark_image.getvalue()
    worker = GenerationWorker(storage=storage, image_provider=provider, colorings_dir=settings.colorings_dir)

    assert worker.process_one()
    original = storage.get_generation(job["id"])
    assert original["status"] == "done"
    assert not provider.edit_calls
    assert Path(original["color_path"]).read_bytes() == provider.color_content
    converted_request = request.model_copy(update={"generation_mode": "line_art_direct"})
    converted = storage.create_generation(converted_request, build_image_prompt(converted_request), source_generation_id=job["id"])
    assert worker.process_one()
    result = storage.get_generation(converted["id"])
    assert result["status"] == "done"
    assert len(provider.edit_calls) == 1
    with Image.open(result["png_path"]) as image:
        assert image.convert("L").getpixel((160, 210)) == 255


def test_prompt_preview_matches_queued_request(tmp_path: Path) -> None:
    payload = valid_payload()
    payload.update(characters=["princess", "skye"], worlds=[], scenes=["beach"], action="riding", custom_idea="They play together on a beach")
    app = create_app(make_settings(tmp_path), image_provider=FakeImageProvider(), start_worker=False)
    with TestClient(app) as client:
        preview = client.post("/api/generations/prompt", json=payload)
        queued = client.post("/api/generations", json=payload)
        prompt = preview.json()["prompts"][0]
        assert prompt == app.state.services.storage.get_generation(queued.json()["id"])["prompt"]
        assert "young princess" in prompt and "Skye from PAW Patrol" in prompt
        assert "They play together on a beach" in prompt
        assert "riding together on a gentle adventure" not in prompt


def test_idle_worker_does_not_exhaust_sqlite_connections(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    provider = FakeImageProvider()
    storage = Storage(settings.db_path)
    storage.init_db()
    worker = GenerationWorker(
        storage=storage,
        image_provider=provider,
        colorings_dir=settings.colorings_dir,
    )

    for _ in range(300):
        assert worker.process_one() is False

    assert storage.list_completed() == []


def test_worker_generates_source_image_and_marks_job_done(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    provider = FakeImageProvider()
    storage = Storage(settings.db_path)
    storage.init_db()
    request = GenerationRequest.model_validate(valid_payload())
    job = storage.create_generation(request, build_image_prompt(request))
    worker = GenerationWorker(
        storage=storage,
        image_provider=provider,
        colorings_dir=settings.colorings_dir,
    )

    assert worker.process_one() is True

    completed = storage.get_generation(job["id"])
    assert completed["status"] == "done"
    assert completed["provider_request_id"] == "req-test-123"
    assert Path(completed["source_path"]).read_bytes() == provider.content
    assert completed["color_path"] is None
    assert Path(completed["png_path"]).is_file()
    assert Path(completed["pdf_path"]).is_file()
    assert len(provider.generate_calls) == 1
    assert len(provider.edit_calls) == 0
    assert provider.generate_calls[0][1] == "landscape"


def test_running_generation_is_requeued_after_restart(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    storage = Storage(settings.db_path)
    storage.init_db()
    request = GenerationRequest.model_validate(valid_payload())
    job = storage.create_generation(request, build_image_prompt(request))
    claimed = storage.claim_next_generation()
    assert claimed and claimed["status"] == "running"

    recovered = storage.recover_interrupted_generations()

    assert recovered == 1
    assert storage.get_generation(job["id"])["status"] == "queued"


def test_background_worker_processes_api_job(tmp_path: Path) -> None:
    provider = FakeImageProvider()
    with TestClient(
        create_app(make_settings(tmp_path), image_provider=provider, start_worker=True)
    ) as client:
        response = client.post("/api/generations", json=valid_payload(mode="color_first"))
        generation_id = response.json()["id"]
        deadline = time.monotonic() + 3
        status_payload = {}
        while time.monotonic() < deadline:
            status_payload = client.get(f"/api/generations/{generation_id}").json()
            if status_payload["status"] == "done":
                break
            time.sleep(0.02)

    assert status_payload["status"] == "done"
    assert status_payload["png_url"] is None
    assert status_payload["pdf_url"] is None
    assert status_payload["color_url"] == f"/colorings/{generation_id}/color.png"
    assert status_payload["color_pdf_url"] == f"/colorings/{generation_id}/color.pdf"
    assert status_payload["pattern_print_url"] is None
    assert len(provider.generate_calls) == 1
    assert len(provider.edit_calls) == 0


def test_deferred_coloring_reuses_edited_outlines_on_restart(tmp_path: Path) -> None:
    settings = make_settings(tmp_path)
    storage = Storage(settings.db_path)
    storage.init_db()
    request = GenerationRequest.model_validate(valid_payload(mode="color_first"))
    original = storage.create_generation(request, build_color_preview_prompt(request))
    request = request.model_copy(update={"generation_mode": "line_art_direct"})
    job = storage.create_generation(request, build_image_prompt(request), source_generation_id=original["id"])
    storage.claim_next_generation()
    settings.colorings_dir.mkdir()
    (settings.colorings_dir / f"{job['id']}-source.png").write_bytes(make_png_bytes())
    provider = FakeImageProvider()
    worker = GenerationWorker(storage=storage, image_provider=provider, colorings_dir=settings.colorings_dir)
    assert worker.process_one()
    completed = storage.get_generation(job["id"])
    assert completed["status"] == "done"
    assert not provider.generate_calls and not provider.edit_calls
    with Image.open(completed["png_path"]) as result:
        assert result.getpixel((result.width // 2, result.height // 2)) != 0


def test_direct_generation_falls_back_to_openai_edit_when_local_processing_fails(tmp_path: Path) -> None:
    class FailingOnceProcessor:
        def __init__(self) -> None:
            self.calls = 0
            self.real = ColoringProcessor()

        def process(
            self,
            *,
            generation_id: int,
            source_path: Path,
            output_dir: Path,
            orientation: str,
        ):
            self.calls += 1
            if self.calls == 1:
                raise RuntimeError("local conversion failed")
            return self.real.process(
                generation_id=generation_id,
                source_path=source_path,
                output_dir=output_dir,
                orientation=orientation,
            )

    settings = make_settings(tmp_path)
    provider = FakeImageProvider()
    storage = Storage(settings.db_path)
    storage.init_db()
    request = GenerationRequest.model_validate(valid_payload())
    job = storage.create_generation(request, build_image_prompt(request))
    worker = GenerationWorker(
        storage=storage,
        image_provider=provider,
        colorings_dir=settings.colorings_dir,
        processor=FailingOnceProcessor(),
    )

    assert worker.process_one() is True

    completed = storage.get_generation(job["id"])
    assert completed["status"] == "done"
    assert completed["color_path"] is None
    assert len(provider.generate_calls) == 1
    assert len(provider.edit_calls) == 1
