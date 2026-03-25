#!/usr/bin/env python3
"""
rm2notion — Sync reMarkable 2 notes to Notion automatically.

Runs on the reMarkable 2 tablet itself. Watches for new/modified notes,
extracts text (typed and handwritten via OCR), and creates entries in
a Notion database.

Author: Yasmine Ison (built with Claude)
License: MIT
"""

import json
import os
import struct
import hashlib
import time
import sys
import logging
import logging.handlers
from pathlib import Path
from datetime import datetime, timezone
from typing import Optional

# ---------------------------------------------------------------------------
# Configuration
# ---------------------------------------------------------------------------

CONFIG_PATH = os.path.expanduser("~/.config/rm2notion/config.json")
STATE_PATH = os.path.expanduser("~/.config/rm2notion/sync_state.json")
XOCHITL_DIR = "/home/root/.local/share/remarkable/xochitl"
LOG_PATH = os.path.expanduser("~/.config/rm2notion/rm2notion.log")

DEFAULT_CONFIG = {
    "notion_api_key": "",
    "notion_database_id": "",
    # -- Task defaults (maps to 🔥 Command_Tasks schema) --
    "default_status": "Backlog",          # Backlog|Waiting|This Week|needs done|In progress|Working|Done|Stale
    "default_priority": "Normal",         # Low|Medium|High|🔥 Critical|Urgent|Normal
    "default_queue_label": "Founder To-Do",  # Founder To-Do|Agent Inbox|Agent Log|System Signal
    "default_task_type": "General",       # Ops|Creative|Admin|Finance|Marketing|Content|Dev|General|Secure Coding
    # -- OCR --
    "ocr_provider": "myscript",          # "myscript" | "google_vision" | "none"
    "myscript_app_key": "",
    "myscript_hmac_key": "",
    "google_vision_api_key": "",
    # -- Sync behaviour --
    "sync_interval_minutes": 15,
    "sync_mode": "per_page",             # "per_page" = one Notion task per page | "per_notebook" = one task per notebook
    "sync_folders": [],                   # empty = sync all; or list folder names
    "sync_notebooks": [],                 # empty = sync all; or whitelist of exact notebook titles
    "ignored_notebooks": [],              # notebook titles to skip
    # -- Folder → Task Type mapping (reMarkable folder name → Notion Task Type) --
    "folder_task_type_map": {
        "dev": "Dev",
        "code": "Dev",
        "coding": "Secure Coding",
        "security": "Secure Coding",
        "marketing": "Marketing",
        "social": "Marketing",
        "content": "Content",
        "writing": "Content",
        "finance": "Finance",
        "budget": "Finance",
        "admin": "Admin",
        "ops": "Ops",
        "creative": "Creative",
        "design": "Creative",
    },
    "log_level": "INFO",
}

# ---------------------------------------------------------------------------
# Logging
# ---------------------------------------------------------------------------

def setup_logging(level: str = "INFO"):
    os.makedirs(os.path.dirname(LOG_PATH), exist_ok=True)
    logging.basicConfig(
        level=getattr(logging, level.upper(), logging.INFO),
        format="%(asctime)s [%(levelname)s] %(message)s",
        handlers=[
            logging.handlers.RotatingFileHandler(LOG_PATH, maxBytes=512000, backupCount=2),
            logging.StreamHandler(sys.stdout),
        ],
    )

logger = logging.getLogger("rm2notion")


# ---------------------------------------------------------------------------
# Config & State helpers
# ---------------------------------------------------------------------------

def load_config() -> dict:
    """Load config from disk, or create default."""
    path = Path(CONFIG_PATH)
    if path.exists():
        with open(path) as f:
            cfg = json.load(f)
        # Merge any new default keys
        for k, v in DEFAULT_CONFIG.items():
            cfg.setdefault(k, v)
        return cfg
    else:
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "w") as f:
            json.dump(DEFAULT_CONFIG, f, indent=2)
        return dict(DEFAULT_CONFIG)


def load_state() -> dict:
    """Load sync state (tracks which notes have been synced and their hashes)."""
    path = Path(STATE_PATH)
    if path.exists():
        with open(path) as f:
            return json.load(f)
    return {"synced": {}}


def save_state(state: dict):
    path = Path(STATE_PATH)
    path.parent.mkdir(parents=True, exist_ok=True)
    with open(path, "w") as f:
        json.dump(state, f, indent=2)


# ---------------------------------------------------------------------------
# reMarkable filesystem helpers
# ---------------------------------------------------------------------------

def list_notebooks(xochitl_dir: str) -> list[dict]:
    """
    Scan xochitl directory and return metadata for all notebooks.
    Each notebook is a UUID directory containing .metadata, .content, etc.
    """
    notebooks = []
    xdir = Path(xochitl_dir)

    if not xdir.exists():
        logger.warning(f"xochitl dir not found: {xochitl_dir}")
        return notebooks

    # Collect all .metadata files
    for meta_file in xdir.glob("*.metadata"):
        uuid = meta_file.stem
        try:
            with open(meta_file) as f:
                metadata = json.load(f)
        except (json.JSONDecodeError, IOError) as e:
            logger.debug(f"Skipping {uuid}: {e}")
            continue

        # Only process "DocumentType" (notebooks), not "CollectionType" (folders)
        if metadata.get("type") != "DocumentType":
            continue

        # Read .content file for page info
        content_file = xdir / f"{uuid}.content"
        content = {}
        if content_file.exists():
            try:
                with open(content_file) as f:
                    content = json.load(f)
            except (json.JSONDecodeError, IOError):
                pass

        notebooks.append({
            "uuid": uuid,
            "title": metadata.get("visibleName", "Untitled"),
            "parent": metadata.get("parent", ""),
            "last_modified": metadata.get("lastModified", "0"),
            "created_time": metadata.get("createdTime", "0"),
            "pinned": metadata.get("pinned", False),
            "content": content,
            "metadata": metadata,
        })

    return notebooks


def get_folder_name(xochitl_dir: str, folder_uuid: str) -> str:
    """Resolve a folder UUID to its visible name."""
    if not folder_uuid or folder_uuid == "trash" or folder_uuid == "":
        return ""
    meta_file = Path(xochitl_dir) / f"{folder_uuid}.metadata"
    if meta_file.exists():
        try:
            with open(meta_file) as f:
                meta = json.load(f)
            return meta.get("visibleName", "")
        except (json.JSONDecodeError, IOError):
            pass
    return ""


def get_folder_path(xochitl_dir: str, folder_uuid: str) -> str:
    """Build the full folder path for a notebook (e.g., 'Work/Projects')."""
    parts = []
    current = folder_uuid
    seen = set()
    while current and current not in ("", "trash") and current not in seen:
        seen.add(current)
        name = get_folder_name(xochitl_dir, current)
        if name:
            parts.append(name)
        # Find parent of this folder
        meta_file = Path(xochitl_dir) / f"{current}.metadata"
        if meta_file.exists():
            try:
                with open(meta_file) as f:
                    meta = json.load(f)
                current = meta.get("parent", "")
            except (json.JSONDecodeError, IOError):
                break
        else:
            break
    parts.reverse()
    return "/".join(parts)


def compute_notebook_hash(xochitl_dir: str, uuid: str) -> str:
    """
    Compute a hash of all .rm files + metadata for change detection.
    If this hash differs from the last sync, we know the note changed.
    """
    hasher = hashlib.sha256()
    base = Path(xochitl_dir)

    # Hash the metadata file
    meta_file = base / f"{uuid}.metadata"
    if meta_file.exists():
        hasher.update(meta_file.read_bytes())

    # Hash all .rm page files
    rm_dir = base / uuid
    if rm_dir.is_dir():
        for rm_file in sorted(rm_dir.glob("*.rm")):
            hasher.update(rm_file.read_bytes())

    return hasher.hexdigest()[:16]


def read_textconversion(xochitl_dir: str, notebook_uuid: str, page_uuid: str) -> str:
    """
    Read the reMarkable's own handwriting-to-text conversion output (no external API needed).
    The tablet saves these when the user taps Convert → Text on a page.
    File: {xochitl_dir}/{notebook_uuid}.textconversion/{page_uuid}.json
    Format: {"checksum": "...", "text": "<p>recognized text</p>"}
    Returns plain text with HTML tags stripped, or "" if not yet converted.
    """
    tc_file = Path(xochitl_dir) / (notebook_uuid + ".textconversion") / (page_uuid + ".json")
    if not tc_file.exists():
        return ""
    try:
        import re
        data = json.loads(tc_file.read_text())
        raw = data.get("text", "")
        text = re.sub(r"<[^>]+>", "\n", raw)
        lines = [l.strip() for l in text.splitlines() if l.strip()]
        return "\n".join(lines)
    except Exception as e:
        logger.debug(f"Could not read textconversion for {page_uuid}: {e}")
        return ""


def get_page_order(xochitl_dir: str, uuid: str) -> list:
    """Return ordered list of non-deleted page UUIDs from the notebook's .content file."""
    content_file = Path(xochitl_dir) / (uuid + ".content")
    try:
        content = json.loads(content_file.read_text())
        # v6 format uses cPages
        cpages = content.get("cPages", {}).get("pages", [])
        if cpages:
            return [p["id"] for p in cpages if not p.get("deleted", False)]
        # v5 format uses pages list
        return content.get("pages", [])
    except Exception:
        return []


def compute_page_hash(xochitl_dir: str, notebook_uuid: str, page_uuid: str) -> str:
    """Hash a single page .rm file for per-page change detection."""
    rm_file = Path(xochitl_dir) / notebook_uuid / (page_uuid + ".rm")
    if rm_file.exists():
        return hashlib.sha256(rm_file.read_bytes()).hexdigest()[:16]
    return "missing"


# ---------------------------------------------------------------------------
# .rm file v6 text extractor (for typed text / Type Folio)
# ---------------------------------------------------------------------------

class RMTextExtractor:
    """
    Lightweight parser for reMarkable v6 .rm files.
    Extracts typed text blocks (from Type Folio keyboard input).

    The v6 format stores text as tagged blocks within the binary file.
    Text blocks are identified by specific tag IDs and contain UTF-8 strings.
    """

    # Known v6 block tags for text content
    TEXT_BLOCK_TAG = b"SceneTextItem"
    TEXT_CONTENT_PREFIX = b"\x04"  # UTF-8 text content marker

    @staticmethod
    def extract_typed_text(rm_file_path: str) -> str:
        """
        Extract typed text from a v6 .rm file.
        Returns concatenated text blocks, or empty string if none found.
        """
        try:
            with open(rm_file_path, "rb") as f:
                data = f.read()
        except IOError:
            return ""

        # Check for v6 header: "reMarkable .lines file, version=6"
        if b"version=6" not in data[:80] and b"version=5" not in data[:80]:
            return ""

        texts = []

        # Strategy: scan for UTF-8 text sequences in the binary data.
        # In v6 files, typed text is stored as length-prefixed UTF-8 strings
        # following specific marker sequences.
        # We look for readable text blocks that are likely typed content.

        i = 0
        while i < len(data) - 4:
            # Look for length-prefixed strings (4-byte LE length + UTF-8 data)
            # that appear to be user-typed text
            try:
                str_len = struct.unpack_from("<I", data, i)[0]
            except struct.error:
                i += 1
                continue

            # Reasonable string length for typed text (2-10000 chars)
            if 2 <= str_len <= 10000 and i + 4 + str_len <= len(data):
                candidate = data[i + 4 : i + 4 + str_len]
                try:
                    text = candidate.decode("utf-8")
                    # Filter: must be mostly printable, have spaces/newlines,
                    # and not look like binary data
                    printable_ratio = sum(
                        1 for c in text if c.isprintable() or c in "\n\r\t"
                    ) / len(text)
                    has_spaces = " " in text or "\n" in text

                    if printable_ratio > 0.85 and has_spaces and len(text) > 10:
                        # Likely real typed text
                        texts.append(text.strip())
                        i += 4 + str_len
                        continue
                except UnicodeDecodeError:
                    pass

            i += 1

        # Deduplicate while preserving order
        seen = set()
        unique_texts = []
        for t in texts:
            if t not in seen:
                seen.add(t)
                unique_texts.append(t)

        return "\n\n".join(unique_texts)

    @staticmethod
    def extract_all_pages(xochitl_dir: str, uuid: str) -> str:
        """Extract typed text from all pages of a notebook."""
        rm_dir = Path(xochitl_dir) / uuid
        if not rm_dir.is_dir():
            return ""

        page_texts = []
        for rm_file in sorted(rm_dir.glob("*.rm")):
            text = RMTextExtractor.extract_typed_text(str(rm_file))
            if text:
                page_texts.append(text)

        return "\n\n---\n\n".join(page_texts)


# ---------------------------------------------------------------------------
# OCR for handwritten notes
# ---------------------------------------------------------------------------

class OCRProvider:
    """Base class for OCR providers."""

    def recognize(self, rm_file_path: str) -> str:
        raise NotImplementedError

    def recognize_png(self, png_file_path: str) -> str:
        """Recognize text from a pre-rendered PNG (e.g. reMarkable thumbnail).
        Override in providers that support image input."""
        return ""


class MyScriptOCR(OCRProvider):
    """
    Uses MyScript Cloud handwriting recognition API.
    Free tier: 2000 requests/month — plenty for personal note sync.
    Sign up at: https://developer.myscript.com/
    """

    API_URL = "https://cloud.myscript.com/api/v4.0/iink/batch"

    def __init__(self, app_key: str, hmac_key: str):
        self.app_key = app_key
        self.hmac_key = hmac_key

    def _rm_to_strokes(self, rm_file_path: str) -> list:
        """
        Parse .rm file and extract stroke data as coordinate arrays.
        Returns list of strokes, each stroke is {"x": [...], "y": [...]}.
        """
        try:
            with open(rm_file_path, "rb") as f:
                data = f.read()
        except IOError:
            return []

        strokes = []
        # Find the stroke data section (after the header)
        # v5/v6 format: header, then layers, each with strokes
        offset = data.find(b"\n") + 1  # Skip header line
        if offset <= 0 or offset >= len(data):
            return []

        try:
            # Try to parse v5 format strokes
            pos = offset
            if pos + 4 > len(data):
                return []

            num_layers = struct.unpack_from("<I", data, pos)[0]
            pos += 4

            for _ in range(min(num_layers, 20)):  # Safety limit
                if pos + 4 > len(data):
                    break
                num_strokes = struct.unpack_from("<I", data, pos)[0]
                pos += 4

                for _ in range(min(num_strokes, 5000)):  # Safety limit
                    if pos + 24 > len(data):
                        break
                    # Stroke header: pen, color, padding, width, unknown, num_points
                    pen = struct.unpack_from("<I", data, pos)[0]
                    pos += 4 * 4  # skip pen, color, padding, width
                    # unknown float
                    pos += 4
                    if pos + 4 > len(data):
                        break
                    num_points = struct.unpack_from("<I", data, pos)[0]
                    pos += 4

                    xs, ys = [], []
                    for _ in range(min(num_points, 50000)):
                        if pos + 24 > len(data):
                            break
                        x, y = struct.unpack_from("<ff", data, pos)
                        xs.append(round(x, 2))
                        ys.append(round(y, 2))
                        pos += 24  # x, y, speed, direction, width, pressure (6 floats)

                    if xs and ys:
                        strokes.append({"x": xs, "y": ys})
        except (struct.error, Exception) as e:
            logger.debug(f"Stroke parsing error: {e}")

        return strokes

    def recognize(self, rm_file_path: str) -> str:
        """Send strokes to MyScript API for handwriting recognition."""
        try:
            import urllib.request
            import hmac as hmac_mod
        except ImportError:
            logger.error("urllib not available")
            return ""

        strokes = self._rm_to_strokes(rm_file_path)
        if not strokes:
            return ""

        # Build MyScript request
        stroke_groups = []
        for i, stroke in enumerate(strokes):
            stroke_groups.append({
                "type": "stroke",
                "x": stroke["x"],
                "y": stroke["y"],
                "id": str(i),
            })

        payload = json.dumps({
            "contentType": "Text",
            "configuration": {
                "lang": "en_US",
                "text": {"mimeTypes": ["text/plain"]},
            },
            "strokeGroups": [{"strokes": stroke_groups}],
        }).encode("utf-8")

        # HMAC authentication
        hmac_value = hmac_mod.new(
            self.hmac_key.encode("utf-8"),
            payload,
            hashlib.sha512,
        ).hexdigest()

        headers = {
            "Content-Type": "application/json",
            "Accept": "application/json",
            "applicationKey": self.app_key,
            "hmac": hmac_value,
        }

        req = urllib.request.Request(self.API_URL, data=payload, headers=headers)
        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                result = json.loads(resp.read())
                # Extract text from response
                items = result.get("items", [])
                texts = []
                for item in items:
                    if item.get("type") == "Text":
                        texts.append(item.get("value", ""))
                return "\n".join(texts)
        except Exception as e:
            logger.error(f"MyScript OCR failed: {e}")
            return ""


class GoogleVisionOCR(OCRProvider):
    """
    Uses Google Cloud Vision API for OCR on reMarkable page thumbnails.
    Supports both a simple API key and a service account JSON file.
    Service account auth uses the openssl CLI (already on the device) to sign JWTs —
    no extra packages needed.
    """

    API_URL = "https://vision.googleapis.com/v1/images:annotate"

    def __init__(self, api_key: str = "", service_account_path: str = ""):
        self.api_key = api_key
        self.service_account_path = service_account_path
        self._access_token: Optional[str] = None
        self._token_expiry: float = 0.0

    def _get_access_token(self) -> str:
        """Obtain an OAuth2 access token from a service account JSON using openssl for JWT signing."""
        import time, base64, subprocess, tempfile, urllib.request, urllib.parse

        now = int(time.time())
        if self._access_token and now < self._token_expiry - 60:
            return self._access_token

        with open(self.service_account_path) as f:
            sa = json.load(f)

        def b64url(data: bytes) -> str:
            return base64.urlsafe_b64encode(data).rstrip(b"=").decode()

        header  = b64url(json.dumps({"alg": "RS256", "typ": "JWT"}).encode())
        payload = b64url(json.dumps({
            "iss":   sa["client_email"],
            "scope": "https://www.googleapis.com/auth/cloud-vision",
            "aud":   sa["token_uri"],
            "iat":   now,
            "exp":   now + 3600,
        }).encode())
        signing_input = f"{header}.{payload}".encode()

        # Write private key to a temp file and sign with openssl dgst
        with tempfile.NamedTemporaryFile(mode="w", suffix=".pem", delete=False) as kf:
            kf.write(sa["private_key"])
            key_path = kf.name
        try:
            proc = subprocess.run(
                ["/usr/bin/openssl", "dgst", "-sha256", "-sign", key_path],
                input=signing_input, capture_output=True,
            )
            if proc.returncode != 0:
                raise RuntimeError(f"openssl signing failed: {proc.stderr.decode()}")
            sig = b64url(proc.stdout)
        finally:
            os.unlink(key_path)

        jwt_token = f"{header}.{payload}.{sig}"

        # Exchange JWT for access token
        body = urllib.parse.urlencode({
            "grant_type": "urn:ietf:params:oauth:grant-type:jwt-bearer",
            "assertion": jwt_token,
        }).encode()
        req = urllib.request.Request(sa["token_uri"], data=body,
                                     headers={"Content-Type": "application/x-www-form-urlencoded"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())

        self._access_token = result["access_token"]
        self._token_expiry = now + result.get("expires_in", 3600)
        logger.debug("Google Vision: obtained new access token")
        return self._access_token

    def _call_api(self, img_b64: str) -> str:
        """Send a base64 image to the Vision API using whichever auth is configured."""
        import urllib.request
        payload = json.dumps({
            "requests": [{"image": {"content": img_b64}, "features": [{"type": "TEXT_DETECTION"}]}]
        }).encode()

        if self.service_account_path:
            token = self._get_access_token()
            req = urllib.request.Request(
                self.API_URL, data=payload,
                headers={"Content-Type": "application/json", "Authorization": f"Bearer {token}"},
            )
        else:
            req = urllib.request.Request(
                f"{self.API_URL}?key={self.api_key}", data=payload,
                headers={"Content-Type": "application/json"},
            )

        with urllib.request.urlopen(req, timeout=30) as resp:
            result = json.loads(resp.read())
            annotations = result.get("responses", [{}])[0].get("textAnnotations", [])
            return annotations[0].get("description", "") if annotations else ""

    def recognize(self, rm_file_path: str) -> str:
        """Fallback: render .rm strokes to SVG and OCR (used only when no thumbnail is available)."""
        import base64
        strokes = MyScriptOCR("", "")._rm_to_strokes(rm_file_path)
        if not strokes:
            return ""
        svg_paths = []
        for stroke in strokes:
            if len(stroke["x"]) < 2:
                continue
            pts = " ".join(f"{x},{y}" for x, y in zip(stroke["x"], stroke["y"]))
            svg_paths.append(f'<polyline points="{pts}" fill="none" stroke="black" stroke-width="2"/>')
        svg = (
            '<?xml version="1.0" encoding="UTF-8"?>'
            '<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 1404 1872">'
            + "".join(svg_paths) + "</svg>"
        )
        try:
            return self._call_api(base64.b64encode(svg.encode()).decode())
        except Exception as e:
            logger.error(f"Google Vision stroke OCR failed: {e}")
            return ""

    def recognize_png(self, png_file_path: str) -> str:
        """Primary path: send the pre-rendered reMarkable thumbnail PNG to Vision API."""
        import base64
        try:
            with open(png_file_path, "rb") as f:
                img_b64 = base64.b64encode(f.read()).decode()
            return self._call_api(img_b64)
        except Exception as e:
            logger.error(f"Google Vision PNG OCR failed: {e}")
            return ""


class NoOCR(OCRProvider):
    """Placeholder when no OCR is configured — typed text only."""

    def recognize(self, rm_file_path: str) -> str:
        return ""


def get_ocr_provider(config: dict) -> OCRProvider:
    """Factory for OCR providers based on config."""
    provider = config.get("ocr_provider", "none")
    if provider == "myscript":
        key = config.get("myscript_app_key", "")
        hmac = config.get("myscript_hmac_key", "")
        if key and hmac:
            return MyScriptOCR(key, hmac)
        logger.warning("MyScript keys not configured, falling back to no OCR")
        return NoOCR()
    elif provider == "google_vision":
        sa_path = config.get("google_vision_service_account", "")
        api_key = config.get("google_vision_api_key", "")
        if sa_path and os.path.exists(sa_path):
            return GoogleVisionOCR(service_account_path=sa_path)
        elif api_key:
            return GoogleVisionOCR(api_key=api_key)
        logger.warning("Google Vision credentials not configured, falling back to no OCR")
        return NoOCR()
    else:
        return NoOCR()


# ---------------------------------------------------------------------------
# Notion API client
# ---------------------------------------------------------------------------

class NotionClient:
    """Lightweight Notion API client using only urllib (no requests needed)."""

    API_BASE = "https://api.notion.com/v1"
    API_VERSION = "2022-06-28"

    def __init__(self, api_key: str, database_id: str):
        self.api_key = api_key
        self.database_id = database_id

    def _request(self, method: str, endpoint: str, body: dict = None) -> dict:
        import urllib.request

        url = f"{self.API_BASE}/{endpoint}"
        data = json.dumps(body).encode("utf-8") if body else None

        req = urllib.request.Request(url, data=data, method=method)
        req.add_header("Authorization", f"Bearer {self.api_key}")
        req.add_header("Notion-Version", self.API_VERSION)
        req.add_header("Content-Type", "application/json")

        try:
            with urllib.request.urlopen(req, timeout=30) as resp:
                return json.loads(resp.read())
        except urllib.error.HTTPError as e:
            error_body = e.read().decode("utf-8", errors="replace")
            logger.error(f"Notion API error {e.code}: {error_body}")
            raise
        except Exception as e:
            logger.error(f"Notion API request failed: {e}")
            raise

    def create_task(
        self,
        title: str,
        content: str,
        status: str = "Backlog",
        priority: str = "Normal",
        task_type: str = "General",
        queue_label: str = "Founder To-Do",
        notes_text: str = "",
        due_date: str = None,
        folder_path: str = "",
    ) -> dict:
        """
        Create a new task in the 🔥 Command_Tasks database.

        Maps to schema:
        - Name (title)       — notebook title
        - Status (status)    — Backlog by default
        - Priority (select)  — Normal by default
        - Task Type (select) — mapped from reMarkable folder
        - Queue Label (select) — Founder To-Do by default
        - Notes (text)       — first ~2000 chars of extracted text
        - Due Date (date)    — optional
        Page body            — full extracted text as content blocks
        """
        # Build properties
        properties = {
            "Name": {
                "title": [{"text": {"content": title[:2000]}}]
            },
            "Status": {
                "status": {"name": status}
            },
            "Priority": {
                "select": {"name": priority}
            },
            "Task Type": {
                "select": {"name": task_type}
            },
            "Queue Label": {
                "select": {"name": queue_label}
            },
        }

        # Notes property — short summary of the extracted text
        summary = notes_text or content
        if summary:
            properties["Notes"] = {
                "rich_text": [{"text": {"content": summary[:2000]}}]
            }

        if due_date:
            properties["Due Date"] = {
                "date": {"start": due_date}
            }

        # Build page content blocks from the full extracted text
        children = []

        # Add source info as a callout
        source_label = f"{folder_path}/{title}" if folder_path else title
        children.append({
            "object": "block",
            "type": "callout",
            "callout": {
                "rich_text": [{"text": {"content": f"Synced from reMarkable: {source_label}"}}],
                "icon": {"emoji": "📱"},
            },
        })

        # Split content into blocks (Notion blocks have a 2000 char limit)
        if content:
            paragraphs = content.split("\n\n")
            for para in paragraphs:
                if para.strip() == "---":
                    children.append({
                        "object": "block",
                        "type": "divider",
                        "divider": {},
                    })
                elif para.strip():
                    text = para.strip()
                    while text:
                        chunk = text[:2000]
                        text = text[2000:]
                        children.append({
                            "object": "block",
                            "type": "paragraph",
                            "paragraph": {
                                "rich_text": [{"text": {"content": chunk}}],
                            },
                        })
        else:
            children.append({
                "object": "block",
                "type": "paragraph",
                "paragraph": {
                    "rich_text": [{"text": {"content": "(Handwritten note — configure OCR in rm2notion config for handwriting recognition.)"}}],
                },
            })

        body = {
            "parent": {"database_id": self.database_id},
            "properties": properties,
            "children": children[:100],  # Notion limit: 100 blocks per request
        }

        return self._request("POST", "pages", body)

    def update_task(
        self,
        page_id: str,
        title: str = None,
        status: str = None,
        priority: str = None,
        task_type: str = None,
        queue_label: str = None,
        notes_text: str = None,
    ) -> dict:
        """Update an existing Command_Tasks page's properties."""
        properties = {}

        if title:
            properties["Name"] = {
                "title": [{"text": {"content": title[:2000]}}]
            }
        if status:
            properties["Status"] = {"status": {"name": status}}
        if priority:
            properties["Priority"] = {"select": {"name": priority}}
        if task_type:
            properties["Task Type"] = {"select": {"name": task_type}}
        if queue_label:
            properties["Queue Label"] = {"select": {"name": queue_label}}
        if notes_text is not None:
            properties["Notes"] = {
                "rich_text": [{"text": {"content": notes_text[:2000]}}]
            }

        body = {"properties": properties}
        return self._request("PATCH", f"pages/{page_id}", body)


# ---------------------------------------------------------------------------
# Main sync logic
# ---------------------------------------------------------------------------

def _detect_markers(content: str, config: dict, folder_path: str) -> dict:
    """Parse template markers from page content and return task field overrides."""
    content_upper = content.upper() if content else ""
    header = content_upper[:300]

    detected_is_agent = "AGENT" in content_upper
    type_markers = {"MEETING": "Ops", "IDEA": "Creative", "DAILY": "General", "TASK": "General"}
    detected_type = next((t for m, t in type_markers.items() if m in header), None)
    pri_markers = {"URGENT": "Urgent", "HIGH": "High", "MED": "Medium", "LOW": "Low"}
    detected_priority = next((p for m, p in pri_markers.items() if "PRI" in header and m in header), None)

    folder_type_map = config.get("folder_task_type_map", {})
    task_type = detected_type or config.get("default_task_type", "General")
    if not detected_type and folder_path:
        for seg in folder_path.lower().split("/"):
            seg = seg.strip()
            if seg in folder_type_map:
                task_type = folder_type_map[seg]
                break

    return {
        "is_agent": detected_is_agent,
        "task_type": "Dev" if detected_is_agent else task_type,
        "priority": detected_priority or config.get("default_priority", "Normal"),
        "queue_label": "Agent Inbox" if detected_is_agent else config.get("default_queue_label", "Founder To-Do"),
        "status": config.get("default_status", "Backlog"),
    }


def sync_page(
    notebook: dict,
    page_uuid: str,
    page_number: int,
    config: dict,
    state: dict,
    notion: NotionClient,
    ocr: OCRProvider,
) -> bool:
    """Sync a single notebook page as its own Notion task. Returns True if synced."""
    notebook_uuid = notebook["uuid"]
    notebook_title = notebook["title"]
    xdir = config.get("xochitl_dir", XOCHITL_DIR)
    state_key = f"{notebook_uuid}/{page_uuid}"

    current_hash = compute_page_hash(xdir, notebook_uuid, page_uuid)
    synced_info = state["synced"].get(state_key, {})
    if synced_info.get("hash") == current_hash:
        return False

    rm_file = Path(xdir) / notebook_uuid / (page_uuid + ".rm")
    if not rm_file.exists():
        return False

    # 1. reMarkable's own Convert-to-Text output (best quality, no external API)
    converted_text = read_textconversion(xdir, notebook_uuid, page_uuid)

    # 2. Typed text via Type Folio keyboard (v6 .rm format)
    typed_text = RMTextExtractor.extract_typed_text(str(rm_file)) if not converted_text else ""

    # 3. External OCR via thumbnail PNG, then raw stroke fallback
    ocr_text = ""
    if not converted_text and not typed_text:
        thumb_file = Path(xdir) / (notebook_uuid + ".thumbnails") / (page_uuid + ".png")
        if thumb_file.exists():
            ocr_text = ocr.recognize_png(str(thumb_file))
        if not ocr_text:
            ocr_text = ocr.recognize(str(rm_file))

    content = converted_text or typed_text or ocr_text

    # Derive task title from first meaningful content line
    # Exact template label words and prefixes to skip when deriving the task title
    SKIP_EXACT  = {"TITLE", "TYPE", "PRI", "BIZ", "AGENT", "DAILY", "IDEA", "MEETING", "TASK",
                   "LOW", "MED", "HIGH", "URGENT", "COMMAND CAPTURE", "COMMAND CAPTURE LS"}
    SKIP_PREFIXES = {"TITLE:", "TYPE:", "PRI:", "BIZ:"}
    if content:
        lines = [l.strip() for l in content.split("\n") if l.strip()]
        meaningful = [
            l for l in lines
            if l.upper() not in SKIP_EXACT
            and not any(l.upper().startswith(p) for p in SKIP_PREFIXES)
        ]
        title = (meaningful[0] if meaningful else lines[0] if lines else "")[:120]
    else:
        title = ""
    if not title:
        title = f"Note {page_number} — {notebook_title} ({datetime.now().strftime('%b %d')})"

    folder_path = get_folder_path(xdir, notebook["parent"])
    markers = _detect_markers(content or "", config, folder_path)

    notes_lines = [l.strip() for l in (content or "").split("\n") if l.strip() and l.strip() != "---"]
    notes_summary = " ".join(notes_lines)[:500]

    logger.info(f"Syncing page {page_number}: {title}")
    try:
        if synced_info.get("notion_page_id"):
            notion.update_task(
                page_id=synced_info["notion_page_id"],
                title=title,
                task_type=markers["task_type"],
                notes_text=notes_summary,
            )
            logger.info(f"Updated Notion task: {title}")
        else:
            result = notion.create_task(
                title=title,
                content=content or "",
                status=markers["status"],
                priority=markers["priority"],
                task_type=markers["task_type"],
                queue_label=markers["queue_label"],
                notes_text=notes_summary,
                folder_path=folder_path,
            )
            synced_info["notion_page_id"] = result.get("id", "")
            logger.info(f"Created Notion task: {title}")

        synced_info["hash"] = current_hash
        synced_info["title"] = title
        synced_info["last_synced"] = datetime.now(tz=timezone.utc).isoformat()
        state["synced"][state_key] = synced_info
        return True
    except Exception as e:
        logger.error(f"Failed to sync page {page_number} ({title}): {e}")
        return False


def sync_notebook(
    notebook: dict,
    config: dict,
    state: dict,
    notion: NotionClient,
    ocr: OCRProvider,
) -> bool:
    """
    Sync a single notebook to Notion.
    Returns True if a new/updated entry was created.
    """
    uuid = notebook["uuid"]
    title = notebook["title"]
    xdir = config.get("xochitl_dir", XOCHITL_DIR)

    # Check if this notebook should be ignored
    if title in config.get("ignored_notebooks", []):
        logger.debug(f"Skipping ignored notebook: {title}")
        return False

    # Check notebook whitelist (if set, only sync notebooks in this list)
    sync_notebooks = config.get("sync_notebooks", [])
    if sync_notebooks and title not in sync_notebooks:
        logger.debug(f"Skipping notebook not in sync_notebooks whitelist: {title}")
        return False

    # Check folder filter
    sync_folders = config.get("sync_folders", [])
    folder_path = get_folder_path(xdir, notebook["parent"])
    if sync_folders:
        folder_name = get_folder_name(xdir, notebook["parent"])
        if folder_name and folder_name not in sync_folders and folder_path not in sync_folders:
            logger.debug(f"Skipping notebook not in sync_folders: {title} ({folder_path})")
            return False

    # --- Per-page mode: each page becomes its own Notion task ---
    if config.get("sync_mode", "per_page") == "per_page":
        page_uuids = get_page_order(xdir, uuid)
        if not page_uuids:
            logger.warning(f"No pages found in notebook: {title}")
            return False
        logger.info(f"Syncing {len(page_uuids)} page(s) from: {title}")
        return any(
            sync_page(notebook, pg_uuid, i, config, state, notion, ocr)
            for i, pg_uuid in enumerate(page_uuids, 1)
        )

    # Compute hash for change detection
    current_hash = compute_notebook_hash(xdir, uuid)
    synced_info = state["synced"].get(uuid, {})

    if synced_info.get("hash") == current_hash:
        logger.debug(f"No changes for: {title}")
        return False

    logger.info(f"Syncing notebook: {title} (folder: {folder_path or 'root'})")

    # --- Extract text ---
    # 1. Try typed text first (Type Folio / keyboard input)
    typed_text = RMTextExtractor.extract_all_pages(xdir, uuid)

    # 2. Try OCR for handwritten content
    ocr_text = ""
    rm_dir = Path(xdir) / uuid
    if rm_dir.is_dir():
        page_ocr = []
        for rm_file in sorted(rm_dir.glob("*.rm")):
            recognized = ocr.recognize(str(rm_file))
            if recognized:
                page_ocr.append(recognized)
        if page_ocr:
            ocr_text = "\n\n---\n\n".join(page_ocr)

    # Combine text sources
    content_parts = []
    if typed_text:
        content_parts.append(typed_text)
    if ocr_text:
        if typed_text:
            content_parts.append("--- Handwritten (OCR) ---")
        content_parts.append(ocr_text)
    content = "\n\n".join(content_parts)

    # --- Detect template markers from extracted text ---
    # The rm2notion reMarkable template has checkable fields:
    #   TYPE: DAILY, IDEA, MEETING, TASK, AGENT
    #   PRI:  LOW, MED, HIGH, URGENT
    # When OCR or typed text contains these markers, override defaults.

    detected_type = None
    detected_priority = None
    detected_is_agent = False
    content_upper = content.upper() if content else ""

    # Check for AGENT marker — routes to Agent Inbox queue
    if "AGENT" in content_upper and any(
        marker in content_upper for marker in ["[X] AGENT", "☑ AGENT", "✓ AGENT", "AGENT ✓"]
    ):
        detected_is_agent = True

    # Fall back to simple keyword detection (user may just write "AGENT" prominently)
    # Check first 200 chars (template header area) for markers
    header_text = content_upper[:300] if content else ""

    # Detect type from template checkboxes or keywords in header
    type_markers = {
        "MEETING": "Ops",       # Meetings → Ops task type
        "IDEA": "Creative",     # Ideas → Creative
        "DAILY": "General",     # Daily notes → General
        "TASK": "General",      # Generic tasks → General
    }
    for marker, ttype in type_markers.items():
        if marker in header_text:
            detected_type = ttype
            break

    # Detect priority from template
    pri_markers = {
        "URGENT": "Urgent",
        "HIGH": "High",
        "MED": "Medium",
        "LOW": "Low",
    }
    for marker, pri in pri_markers.items():
        if f"PRI" in header_text and marker in header_text:
            detected_priority = pri
            break

    # Simple "AGENT" anywhere in first line or title also triggers agent routing
    title_upper = title.upper()
    if "AGENT" in title_upper:
        detected_is_agent = True

    # --- Determine Task Type from folder name (template markers override) ---
    task_type = config.get("default_task_type", "General")
    folder_type_map = config.get("folder_task_type_map", {})
    if detected_type:
        task_type = detected_type
    elif folder_path:
        for segment in folder_path.lower().split("/"):
            segment = segment.strip()
            if segment in folder_type_map:
                task_type = folder_type_map[segment]
                break
            for keyword, mapped_type in folder_type_map.items():
                if keyword in segment:
                    task_type = mapped_type
                    break

    # --- Other task defaults (template markers override config defaults) ---
    status = config.get("default_status", "Backlog")
    priority = detected_priority or config.get("default_priority", "Normal")

    # AGENT marker → route to Agent Inbox instead of Founder To-Do
    if detected_is_agent:
        queue_label = "Agent Inbox"
        task_type = "Dev"  # Agent tasks are dev tasks
    else:
        queue_label = config.get("default_queue_label", "Founder To-Do")

    # --- Build short notes summary (first meaningful line of content) ---
    notes_summary = ""
    if content:
        # Take first ~500 chars as a summary for the Notes property
        lines = [l.strip() for l in content.split("\n") if l.strip() and l.strip() != "---"]
        notes_summary = " ".join(lines)[:500]
        if folder_path:
            notes_summary = f"[{folder_path}] {notes_summary}"

    # --- Create or update in Notion ---
    try:
        if synced_info.get("notion_page_id"):
            # Update existing task
            notion.update_task(
                page_id=synced_info["notion_page_id"],
                title=title,
                task_type=task_type,
                notes_text=notes_summary,
            )
            logger.info(f"Updated Notion task for: {title}")
        else:
            # Create new task
            result = notion.create_task(
                title=title,
                content=content,
                status=status,
                priority=priority,
                task_type=task_type,
                queue_label=queue_label,
                notes_text=notes_summary,
                folder_path=folder_path,
            )
            synced_info["notion_page_id"] = result.get("id", "")
            logger.info(f"Created Notion task for: {title}")

        # Update sync state
        synced_info["hash"] = current_hash
        synced_info["title"] = title
        synced_info["last_synced"] = datetime.now(tz=timezone.utc).isoformat()
        state["synced"][uuid] = synced_info
        return True

    except Exception as e:
        logger.error(f"Failed to sync {title}: {e}")
        return False


def run_sync(config: dict = None):
    """Main sync entry point: scan all notebooks and sync changes."""
    if config is None:
        config = load_config()

    setup_logging(config.get("log_level", "INFO"))
    logger.info("=" * 50)
    logger.info("rm2notion sync started")

    # Validate config
    if not config.get("notion_api_key"):
        logger.error(
            "Notion API key not configured!\n"
            f"Edit {CONFIG_PATH} and add your Notion integration token.\n"
            "Get one at: https://www.notion.so/my-integrations"
        )
        sys.exit(1)

    state = load_state()
    notion = NotionClient(config["notion_api_key"], config["notion_database_id"])
    ocr = get_ocr_provider(config)
    xdir = config.get("xochitl_dir", XOCHITL_DIR)

    # Scan notebooks
    notebooks = list_notebooks(xdir)
    logger.info(f"Found {len(notebooks)} notebooks")

    synced_count = 0
    error_count = 0

    for nb in notebooks:
        try:
            if sync_notebook(nb, config, state, notion, ocr):
                synced_count += 1
                save_state(state)  # Save after each successful sync
        except Exception as e:
            logger.error(f"Error syncing {nb['title']}: {e}")
            error_count += 1

    logger.info(
        f"Sync complete: {synced_count} synced, "
        f"{error_count} errors, "
        f"{len(notebooks) - synced_count - error_count} unchanged"
    )
    save_state(state)


def run_daemon(config: dict = None):
    """Run as a continuous daemon with periodic syncs."""
    if config is None:
        config = load_config()

    interval = config.get("sync_interval_minutes", 15) * 60
    logger.info(f"Starting rm2notion daemon (interval: {interval}s)")

    while True:
        try:
            run_sync(config)
        except Exception as e:
            logger.error(f"Sync cycle failed: {e}")
        time.sleep(interval)


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def print_usage():
    print("""
rm2notion — Sync reMarkable notes to Notion

Usage:
  rm2notion.py sync        Run a one-time sync
  rm2notion.py daemon      Run continuously (use with systemd)
  rm2notion.py status      Show sync status
  rm2notion.py config      Show current config path & values
  rm2notion.py list        List all notebooks found on device
  rm2notion.py help        Show this help

Config: ~/.config/rm2notion/config.json
State:  ~/.config/rm2notion/sync_state.json
Log:    ~/.config/rm2notion/rm2notion.log
""")


def cmd_status():
    state = load_state()
    synced = state.get("synced", {})
    print(f"Synced notebooks: {len(synced)}")
    for uuid, info in synced.items():
        print(f"  [{uuid[:8]}] {info.get('title', '?')} — last synced: {info.get('last_synced', 'never')}")


def cmd_config():
    config = load_config()
    print(f"Config path: {CONFIG_PATH}")
    print(f"State path:  {STATE_PATH}")
    print(f"Log path:    {LOG_PATH}")
    print(f"\nCurrent config:")
    # Redact sensitive keys
    display = dict(config)
    for key in ("notion_api_key", "myscript_app_key", "myscript_hmac_key", "google_vision_api_key"):
        if display.get(key):
            display[key] = display[key][:8] + "..." + display[key][-4:]
    print(json.dumps(display, indent=2))


def cmd_list():
    config = load_config()
    xdir = config.get("xochitl_dir", XOCHITL_DIR)
    notebooks = list_notebooks(xdir)
    print(f"Found {len(notebooks)} notebooks:\n")
    for nb in sorted(notebooks, key=lambda n: n["title"]):
        folder = get_folder_path(xdir, nb["parent"])
        prefix = f"{folder}/" if folder else ""
        try:
            ts = int(nb["last_modified"]) / 1000
            date = datetime.fromtimestamp(ts).strftime("%Y-%m-%d %H:%M")
        except (ValueError, OSError):
            date = "unknown"
        print(f"  {prefix}{nb['title']}  ({date})  [{nb['uuid'][:8]}]")


def main():
    if len(sys.argv) < 2:
        print_usage()
        sys.exit(0)

    cmd = sys.argv[1].lower()

    if cmd == "sync":
        run_sync()
    elif cmd == "daemon":
        run_daemon()
    elif cmd == "status":
        cmd_status()
    elif cmd == "config":
        cmd_config()
    elif cmd == "list":
        cmd_list()
    elif cmd in ("help", "-h", "--help"):
        print_usage()
    else:
        print(f"Unknown command: {cmd}")
        print_usage()
        sys.exit(1)


if __name__ == "__main__":
    main()
