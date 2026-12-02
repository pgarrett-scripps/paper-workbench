"""Loopback-only review viewer with durable decisions and native revisions.

The served path is a manuscript workspace, or a PeerReviewAgents run folder.
A run folder serves its ``manuscript`` workspace with the run's review listed
as ``run``. Decisions on it are saved in that workspace, never in the review.
"""
from datetime import datetime, timezone
import io
import json
import mimetypes
import re
import shutil
import subprocess
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from urllib.parse import parse_qs, urlparse
import zipfile

from peerreviewagents import export_draft, verify_workspace
from peerreviewagents.workspace import digest, read_json, write_json

from .ai_detection import detector_view
from .revisions import (AUTHOR_STATUSES, checkout, create_revision, head, ledger_of, ledger_view, snapshot,
                        source_spans, valid_id)
from .run_view import (NO_ENGINE_ID, RUN_REVIEW_ID, RunError, applicable, locate, main_document, run_review,
                       source_sha256)


LOCK = threading.Lock()
ASSETS = Path(__file__).parent / "web"
REVIEW_ID = re.compile(r"[a-z0-9_-]{1,50}")
STALE_RENDER_SECONDS = 300
# Where the engine's import keeps the PDF it read, inside a manuscript workspace.
ORIGINAL_PDF = Path("original") / "original.pdf"


def paper_view(base):
    """The manuscript as the viewer reads it: each document's lines and the map row of every piece.

    A piece has no id. The viewer finds a passage by its document and line, as a finding cites it.
    ``pages`` is each page's size in the points a box is written in, so the viewer can place a box on
    a page image. It is empty when the sizes were not recorded, and the viewer then draws no box.
    A piece of a Scaffold draft also carries ``native``: the source file it was read from, whether
    that source can be edited in place, and the Word geometry of a table when its source had one.
    ``ai_read`` is the engine's account of its Read stage: whether a model read the page images, which
    model, and ``lost_pages``, the pages the converter returned nothing from. Each map row's ``source``
    says whether its text is the converter's (``text``), read again from the page image by that model
    (``ai-reconstructed``, with the converter's reading in ``original``) or written by it (``ai``).
    """
    manifest = base.manifest
    native = {(document, tuple(entry["lines"])): entry
              for document, entries in source_spans(base).items() for entry in entries}
    pieces = []
    for row in base.rows:
        entry = native.get((row.get("document") or main_document(base), tuple(row["lines"])))
        if entry is not None:
            row = {**row, "native": {"file": entry["file"], "editable": entry["editable"],
                                     "table_structure": entry.get("table_structure")}}
        pieces.append(row)
    return {"id": base.paper_id, "title": base.title, "source_sha256": source_sha256(base),
            "statistics": manifest.get("statistics") or {}, "warnings": manifest.get("warnings") or [],
            "assets": manifest.get("assets") or [], "main": main_document(base),
            "documents": {name: base.lines[name] for name in base.document_names()},
            "pieces": pieces, "pages": manifest.get("pages") or [], "ai_read": manifest.get("ai_read") or {}}


def pdf_pages(base):
    """How many pages the imported PDF has, or 0 when the workspace holds none."""
    pages = (base.manifest.get("statistics") or {}).get("pdf_pages")
    return pages if type(pages) is int and pages > 0 else 0


def clear_stale_renders(folder):
    """Remove render folders a killed server left behind. A live render ends within its 30 second timeout."""
    for stale in folder.glob(".render-*"):
        try:
            if time.time() - stale.lstat().st_mtime > STALE_RENDER_SECONDS:
                shutil.rmtree(stale)
        except OSError:
            continue


def make_server(root, port=38744):
    root, run = locate(root)
    try:
        original = verify_workspace(root)
    except ValueError as exc:
        # The engine refuses a manuscript that does not say which shape it is, or no longer matches its
        # manifest, by name. serve prints that refusal as it is, not as a traceback.
        raise RunError(str(exc)) from None
    if run:
        # Read the run once before serving, so a run the viewer cannot open fails here in plain words.
        run_review(run, original)
    clear_stale_renders(root / "page_images")

    def selected(query):
        requested = query.get("draft", [None])[0]
        if requested is None:
            requested = head(root)["revision_id"] if (root / "scaffold").is_dir() else "original"
        valid_id(requested)
        path, paper = snapshot(root, requested)
        return requested, path, paper

    def reviews(path):
        folder = path / "reviews"
        saved = [item.stem for item in sorted(folder.glob("*.json"))] if folder.is_dir() else []
        # The run reviewed the original manuscript, so revisions never list it.
        if run and path == root:
            return [RUN_REVIEW_ID] + [rid for rid in saved if rid != RUN_REVIEW_ID]
        return saved

    def exports(paper):
        records = []
        folder = root / 'exports'
        for path in folder.glob('*/export.json'):
            if path.is_symlink() or path.parent.is_symlink() or not path.resolve().is_relative_to(folder.resolve()):
                continue
            try:
                record = read_json(path)
                valid_id(path.parent.name)
            except (ValueError, OSError):
                continue
            if record.get('paper_id') == paper.paper_id and record.get('source_sha256') == source_sha256(paper):
                records.append({'id':path.parent.name, 'modified':path.stat().st_mtime,
                    'files':[name for name in ('paper.pdf','paper.docx','review.docx') if name in record.get('files',{})]})
        return sorted(records, key=lambda record: record['modified'], reverse=True)

    def review_for(path, paper, rid):
        if not isinstance(rid, str) or not REVIEW_ID.fullmatch(rid):
            raise ValueError("Invalid review ID")
        if run and rid == RUN_REVIEW_ID and path == root:
            return run_review(run, paper)
        return read_json(path / "reviews" / f"{rid}.json")

    def decisions_for(path, paper, rid):
        review_for(path, paper, rid)
        target = path / "decisions" / f"{rid}.json"
        return read_json(target) if target.exists() else {
            "paper_id": paper.paper_id, "review_id": rid, "revision": 0,
            "items": {}, "annotations": {},
        }

    def revision_state(draft):
        revisions = [{"id": "original", "parent": None, "paper_id": original.paper_id}]
        folder = root / "revisions"
        if folder.is_dir():
            for path in sorted(folder.iterdir()):
                if not path.is_dir() or not REVIEW_ID.fullmatch(path.name):
                    continue
                snapshot(root, path.name)
                metadata = read_json(path / "revision.json") if (path / "revision.json").exists() else {"id": path.name}
                revisions.append(metadata)
        current = head(root)
        path, paper = snapshot(root, draft)
        return {
            "selected": draft, "head": current,
            "native": (path / "scaffold").is_dir(),
            "revisions": revisions,
            "has_original_pdf": (root / ORIGINAL_PDF).is_file(),
            "has_revision_pdf": (path / "artifacts" / "paper.pdf").is_file(),
            "has_source": (path / "scaffold").is_dir(),
        }

    class Handler(BaseHTTPRequestHandler):
        def send(self, status, body, kind="application/json", *, disposition=None):
            data = json.dumps(body, ensure_ascii=False).encode() if kind == "application/json" else body
            self.send_response(status)
            self.send_header("Content-Type", kind + "; charset=utf-8" if kind.startswith(("text/", "application/json")) else kind)
            self.send_header("Content-Length", str(len(data)))
            self.send_header("Cache-Control", "no-store")
            self.send_header("X-Content-Type-Options", "nosniff")
            self.send_header("Content-Security-Policy", "default-src 'self'; script-src 'self'; style-src 'self'; img-src 'self' data:; object-src 'none'; frame-ancestors 'none'")
            if disposition:
                self.send_header("Content-Disposition", disposition)
            self.end_headers()
            if self.command != "HEAD":
                self.wfile.write(data)

        def allowed_hosts(self):
            port = self.server.server_port
            return {f"127.0.0.1:{port}", f"localhost:{port}"}

        def parse_request(self):
            """Check Host before any method runs, so a DNS rebinding page cannot read the workspace."""
            if not super().parse_request():
                return False
            if self.headers.get("Host") not in self.allowed_hosts():
                self.send(403, {"error": "Local host required"})
                return False
            return True

        def post_value(self):
            origin = self.headers.get("Origin")
            allowed_origins = {f"http://{value}" for value in self.allowed_hosts()}
            if origin and origin not in allowed_origins:
                self.send(403, {"error": "Same-origin request required"})
                return None
            if self.headers.get("Content-Type", "").split(";")[0] != "application/json":
                self.send(400, {"error": "Expected a JSON request"})
                return None
            length = int(self.headers.get("Content-Length", "0"))
            if not 0 < length < 20000:
                raise ValueError("Invalid request size")
            value = json.loads(self.rfile.read(length))
            if not isinstance(value, dict):
                raise ValueError("Expected a JSON object")
            return value

        def do_GET(self):
            try:
                url = urlparse(self.path)
                name = "index.html" if url.path == "/" else url.path.lstrip("/")
                if name in ("index.html", "app.js", "style.css"):
                    # The viewer shell holds no manuscript data, so it skips workspace verification.
                    kind = {".html": "text/html", ".js": "text/javascript", ".css": "text/css"}[Path(name).suffix]
                    return self.send(200, (ASSETS / name).read_bytes(), kind)
                query = parse_qs(url.query)
                draft, workspace, paper = selected(query)
                rid = query.get("review", ["workspace"])[0]
                if url.path == "/api/paper":
                    return self.send(200, paper_view(paper))
                if url.path == "/api/revisions":
                    return self.send(200, revision_state(draft))
                if url.path == '/api/exports':
                    return self.send(200, exports(paper))
                export_match = re.fullmatch(r'/exports/([a-z0-9_-]{1,50})/(paper\.pdf|paper\.docx|review\.docx)', url.path)
                if export_match:
                    export_id, name = export_match.groups()
                    if not any(record['id'] == export_id and name in record['files'] for record in exports(paper)):
                        raise ValueError('Export does not belong to the selected manuscript draft')
                    directory = root / 'exports' / export_id
                    path = directory / name
                    if path.is_symlink() or not path.resolve().is_relative_to(directory.resolve()):
                        raise ValueError('Export file escapes its package')
                    data = path.read_bytes()
                    if digest(data) != read_json(directory / 'export.json')['files'][name]:
                        raise ValueError('Export file changed after verification')
                    mime = 'application/pdf' if name.endswith('.pdf') else 'application/vnd.openxmlformats-officedocument.wordprocessingml.document'
                    return self.send(200, data, mime,
                        disposition=('inline' if name.endswith('.pdf') else 'attachment') + f'; filename="{name}"')
                if url.path == "/api/reviews":
                    return self.send(200, reviews(workspace))
                if url.path == "/api/review":
                    return self.send(200, review_for(workspace, paper, rid))
                if url.path == "/api/decisions":
                    return self.send(200, decisions_for(workspace, paper, rid))
                if url.path == "/api/ledger":
                    return self.send(200, ledger_view(ledger_of(workspace)))
                if url.path == "/api/detector":
                    return self.send(200, detector_view(root, draft))
                if url.path == "/api/export":
                    verify_workspace(workspace)
                    review = review_for(workspace, paper, rid)
                    package = export_draft(paper, review, applicable(review, decisions_for(workspace, paper, rid)))
                    # A run's verdict, tracks and specialist reports travel with its package.
                    if "run" in review:
                        package["run"] = review["run"]
                    return self.send(200, package)
                if url.path == "/original.pdf":
                    target = root / ORIGINAL_PDF
                    if not target.is_file():
                        return self.send(404, {"error": "Original PDF is unavailable"})
                    return self.send(200, target.read_bytes(), "application/pdf")
                if url.path == "/draft.pdf":
                    target = workspace / "artifacts" / "paper.pdf"
                    if not target.is_file():
                        return self.send(404, {"error": "Compiled revision PDF is unavailable"})
                    return self.send(200, target.read_bytes(), "application/pdf")
                if url.path == "/source.zip":
                    source = workspace / "scaffold"
                    if not source.is_dir():
                        return self.send(404, {"error": "Native source is unavailable"})
                    verify_workspace(workspace)
                    archive = io.BytesIO()
                    with zipfile.ZipFile(archive, "w", zipfile.ZIP_DEFLATED) as bundle:
                        for path in sorted(source.rglob("*")):
                            if path.is_file():
                                bundle.write(path, Path("scaffold") / path.relative_to(source))
                    return self.send(200, archive.getvalue(), "application/zip",
                                     disposition=f'attachment; filename="{draft}-source.zip"')
                match = re.fullmatch(r"/pages/(\d+)\.png", url.path)
                if match:
                    page = int(match.group(1))
                    # Pages are the original PDF's, whichever draft is selected.
                    if not 1 <= page <= pdf_pages(original):
                        raise ValueError("Unknown PDF page")
                    target = root / "page_images" / f"{page:03d}.png"
                    if not target.exists():
                        with LOCK:
                            # Render into a private folder and rename, so no request reads a partial image.
                            if not target.exists():
                                target.parent.mkdir(exist_ok=True)
                                with tempfile.TemporaryDirectory(dir=target.parent, prefix=".render-") as scratch:
                                    output = Path(scratch) / "page"
                                    try:
                                        subprocess.run(["pdftoppm", "-f", str(page), "-l", str(page),
                                            "-scale-to", "1800", "-singlefile", "-png", str(root / ORIGINAL_PDF),
                                            str(output)], check=True, capture_output=True, timeout=30)
                                    except subprocess.SubprocessError:
                                        # The exception text holds the full command and workspace paths.
                                        raise ValueError(f"Could not render page {page} of the original PDF") from None
                                    output.with_suffix(".png").replace(target)
                    return self.send(200, target.read_bytes(), "image/png")
                if url.path.startswith("/supplements/"):
                    path = (workspace / url.path.lstrip("/")).resolve()
                    if path.parent != workspace / "supplements" or path.suffix not in (".png", ".jpg", ".pdf", ".docx"):
                        raise ValueError("Unavailable supplement format")
                    mime = {".png": "image/png", ".jpg": "image/jpeg", ".pdf": "application/pdf",
                            ".docx": "application/vnd.openxmlformats-officedocument.wordprocessingml.document"}[path.suffix]
                    return self.send(200, path.read_bytes(), mime)
                if url.path.startswith("/scaffold/"):
                    path = (workspace / url.path.lstrip("/")).resolve()
                    source = (workspace / "scaffold").resolve()
                    if not path.is_relative_to(source) or not path.is_file():
                        raise ValueError("Unavailable source asset")
                    if path.suffix.lower() in ('.png', '.jpg', '.jpeg', '.gif', '.webp', '.pdf'):
                        mime = mimetypes.guess_type(path.name)[0] or "application/octet-stream"
                        return self.send(200, path.read_bytes(), mime)
                    return self.send(200, path.read_bytes(), "application/octet-stream",
                                     disposition='attachment')
                return self.send(404, {"error": "Not found"})
            except (ValueError, FileNotFoundError, KeyError, UnicodeDecodeError) as exc:
                self.send(400, {"error": str(exc)})

        def do_POST(self):
            try:
                url = urlparse(self.path)
                if url.path not in ("/api/decisions", "/api/revisions", "/api/checkout"):
                    return self.send(404, {"error": "Not found"})
                value = self.post_value()
                if value is None:
                    return
                draft, workspace, paper = selected(parse_qs(url.query))
                with LOCK:
                    if url.path == "/api/decisions":
                        verify_workspace(workspace)
                        rid = value["review_id"]
                        review = review_for(workspace, paper, rid)
                        decisions = decisions_for(workspace, paper, rid)
                        if value["revision"] != decisions["revision"]:
                            return self.send(409, {"error": "Another tab changed the decisions. Reload before saving."})
                        finding = next((item for item in review["findings"]
                                        if item["id"] == value["annotation_id"]), None)
                        if finding is None:
                            raise ValueError("Unknown annotation")
                        if finding.get("decidable") is False:
                            raise ValueError(NO_ENGINE_ID)
                        status = value["status"]
                        allowed = ("accepted", "rejected", "proposed") if finding["kind"] == "edit" else ("noted", "proposed")
                        if status not in allowed:
                            raise ValueError("Invalid decision for this finding")
                        annotations = decisions.setdefault("annotations", {})
                        previous = annotations.get(finding["id"], {})
                        comment = value.get("author_comment", previous.get("author_comment", ""))
                        issue_status = value.get("issue_status", previous.get("issue_status", "open"))
                        rationale = value.get("rationale", previous.get("rationale", ""))
                        if not isinstance(comment, str) or len(comment) > 4000:
                            raise ValueError("Author comment is too long")
                        if issue_status not in AUTHOR_STATUSES:
                            raise ValueError("Issue status must be open, addressed or declined")
                        if not isinstance(rationale, str) or len(rationale) > 2000:
                            raise ValueError("Issue rationale is too long")
                        if issue_status != "open" and not rationale.strip():
                            raise ValueError("Addressed and declined issues require a rationale")
                        decisions["items"][finding["id"]] = status
                        export_draft(paper, review, applicable(review, decisions))
                        next_revision = decisions["revision"] + 1
                        history = list(previous.get("history", []))
                        history.append({"revision": next_revision,
                            "at": datetime.now(timezone.utc).isoformat(), "wording_decision": status,
                            "author_comment": comment, "issue_status": issue_status,
                            "rationale": rationale})
                        annotations[finding["id"]] = {"author_comment": comment,
                            "issue_status": issue_status, "rationale": rationale, "history": history}
                        decisions["revision"] = next_revision
                        write_json(workspace / "decisions" / f"{rid}.json", decisions)
                        return self.send(200, decisions)
                    if url.path == "/api/revisions":
                        revision_id = valid_id(value["revision_id"])
                        expected = value["expected_head"]
                        if not isinstance(expected, dict):
                            raise ValueError('Expected head must be a revision record')
                        if draft != expected.get("revision_id"):
                            raise ValueError("Create the revision from the active draft")
                        rid = value["review_id"]
                        review = review_for(workspace, paper, rid)
                        decisions = decisions_for(workspace, paper, rid)
                        if value.get("decision_revision") != decisions["revision"]:
                            return self.send(409, {"error": "Decisions changed before the revision build. Reload and retry."})
                        metadata = create_revision(root, review, applicable(review, decisions), revision_id, expected,
                                                   build=True)
                        return self.send(201, {"revision": metadata, "head": head(root)})
                    target = valid_id(value["revision_id"])
                    updated = checkout(root, target, value["expected_head"])
                    return self.send(200, updated)
            except (ValueError, KeyError, OSError, json.JSONDecodeError, TypeError, subprocess.SubprocessError) as exc:
                self.send(400, {"error": str(exc)})

        def log_message(self, format, *args):
            return

    return ThreadingHTTPServer(("127.0.0.1", port), Handler)


def serve(root, port=38744):
    """Serve a manuscript workspace, or a run folder with its review, on the loopback address."""
    server = make_server(root, port)
    print(f"Review workspace: http://127.0.0.1:{server.server_port}", flush=True)
    server.serve_forever()
