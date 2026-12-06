import os
import io
import re
import json
import shutil
import base64
import struct
import sqlite3
import zipfile
import tempfile
import ipaddress
import logging
import subprocess
from typing import List, Optional, Tuple
from telethon.sessions import SQLiteSession, StringSession

try:
    import pyzipper
except ImportError:
    pyzipper = None

logger = logging.getLogger(__name__)

def sqlite_to_string_session(dc_id: int, server_address: str, port: int, auth_key_bytes: bytes) -> str:
    """Encodes DC, IP, Port, and 256-byte AuthKey into standard Telethon StringSession (version 1)."""
    ip = ipaddress.ip_address(server_address).packed
    data = struct.pack(f'>B{len(ip)}sH256s', dc_id, ip, port, auth_key_bytes)
    return '1' + base64.urlsafe_b64encode(data).decode('ascii')

def string_session_to_sqlite_bytes(session_str: str) -> bytes | None:
    """Converts a standard Telethon StringSession into raw bytes of an SQLite .session file."""
    if not session_str or not session_str.startswith('1'):
        return None
    try:
        s_loaded = StringSession(session_str)
        if not s_loaded.auth_key:
            return None

        with tempfile.NamedTemporaryFile(suffix='.session', delete=False) as f:
            tmp_path = f.name

        try:
            base_name = tmp_path[:-8] if tmp_path.endswith('.session') else tmp_path
            sq = SQLiteSession(base_name)
            sq._dc_id = s_loaded._dc_id
            sq._server_address = s_loaded._server_address
            sq._port = s_loaded._port
            sq._auth_key = s_loaded._auth_key
            sq._update_session_table()
            sq.save()
            sq.close()
            with open(tmp_path, 'rb') as f:
                return f.read()
        finally:
            if os.path.exists(tmp_path):
                try:
                    os.remove(tmp_path)
                except Exception:
                    pass
    except Exception as e:
        logger.warning(f"Error converting StringSession to SQLite: {e}")
        return None

DC_DEFAULT_IPS = {
    1: '149.154.175.53',
    2: '149.154.167.51',
    3: '149.154.175.100',
    4: '149.154.167.91',
    5: '91.108.56.130',
}


def pyrogram_string_to_telethon_string(session_str: str) -> Optional[str]:
    """Converts a Pyrogram StringSession (v1 263/267B or v2 271B) into a Telethon StringSession."""
    s = (session_str or "").strip().strip('"\' ,;{}[]')
    if not s or len(s) < 300 or len(s) > 420 or any(c.isspace() for c in s):
        return None
    if not re.fullmatch(r'[A-Za-z0-9_+/=-]+', s):
        return None

    # Do not treat valid Telethon StringSessions as Pyrogram
    if s.startswith('1'):
        try:
            loaded = StringSession(s)
            if loaded.auth_key:
                return None
        except Exception:
            pass

    try:
        padded = s + '=' * (-len(s) % 4)
        raw = base64.urlsafe_b64decode(padded)
    except Exception:
        return None

    dc_id = None
    test_mode = False
    auth_key = None

    try:
        if len(raw) == 271:
            if raw[5] not in (0, 1) or raw[270] not in (0, 1):
                return None
            dc_id, _api_id, test_mode, auth_key, _user_id, _is_bot = struct.unpack(">BI?256sQ?", raw)
        elif len(raw) == 267:
            if raw[1] not in (0, 1) or raw[266] not in (0, 1):
                return None
            dc_id, test_mode, auth_key, _user_id, _is_bot = struct.unpack(">B?256sQ?", raw)
        elif len(raw) == 263:
            if raw[1] not in (0, 1) or raw[262] not in (0, 1):
                return None
            dc_id, test_mode, auth_key, _user_id, _is_bot = struct.unpack(">B?256sI?", raw)
        else:
            return None
    except Exception:
        return None

    if test_mode or int(dc_id) not in DC_DEFAULT_IPS:
        return None
    if not isinstance(auth_key, (bytes, bytearray)) or len(auth_key) != 256 or bytes(auth_key) == (b"\x00" * 256):
        return None

    try:
        return sqlite_to_string_session(int(dc_id), DC_DEFAULT_IPS[int(dc_id)], 443, bytes(auth_key))
    except Exception:
        return None


def extract_string_from_session_bytes(session_bytes: bytes) -> str | None:
    """Extracts Telethon StringSession from raw Telethon or Pyrogram .session SQLite file bytes."""
    with tempfile.NamedTemporaryFile(suffix='.session', delete=False) as tmp:
        tmp.write(session_bytes)
        tmp_path = tmp.name

    try:
        # Attempt 1: Direct Telethon SQLite reading (has server_address and port)
        conn = None
        try:
            conn = sqlite3.connect(tmp_path)
            cur = conn.cursor()
            cur.execute("SELECT dc_id, server_address, port, auth_key FROM sessions LIMIT 1")
            row = cur.fetchone()
            if row and row[3]:
                dc_id, server_address, port, auth_key = row
                if isinstance(auth_key, (bytes, bytearray)) and len(auth_key) == 256:
                    try:
                        return sqlite_to_string_session(int(dc_id), str(server_address), int(port), bytes(auth_key))
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        # Attempt 2: Pyrogram SQLite reading (has dc_id and auth_key, no server_address/port)
        conn = None
        try:
            conn = sqlite3.connect(tmp_path)
            cur = conn.cursor()
            cur.execute("SELECT dc_id, auth_key FROM sessions LIMIT 1")
            row = cur.fetchone()
            if row and row[0] is not None and isinstance(row[1], (bytes, bytearray)) and len(row[1]) == 256:
                dc_id = int(row[0])
                if dc_id in DC_DEFAULT_IPS and bytes(row[1]) != (b"\x00" * 256):
                    try:
                        return sqlite_to_string_session(dc_id, DC_DEFAULT_IPS[dc_id], 443, bytes(row[1]))
                    except Exception:
                        pass
        except Exception:
            pass
        finally:
            if conn is not None:
                try:
                    conn.close()
                except Exception:
                    pass

        # Attempt 3: Telethon SQLiteSession fallback
        try:
            base_path = tmp_path[:-8] if tmp_path.endswith('.session') else tmp_path
            sess = SQLiteSession(base_path)
            try:
                s = StringSession.save(sess)
                if s:
                    return s
            finally:
                sess.close()
        except Exception:
            pass
    finally:
        if os.path.exists(tmp_path):
            try:
                os.remove(tmp_path)
            except Exception:
                pass
    return None

def hex_auth_key_to_string_session(hex_str: str, dc_id: int = 2) -> str | None:
    """Converts a 256-byte (512 hex chars) auth key and DC into standard Telethon StringSession."""
    try:
        clean_hex = hex_str.strip()
        if len(clean_hex) != 512:
            return None
        auth_key_bytes = bytes.fromhex(clean_hex)
        ip_str = DC_DEFAULT_IPS.get(int(dc_id), '91.108.56.130')
        return sqlite_to_string_session(int(dc_id), ip_str, 443, auth_key_bytes)
    except Exception:
        return None

def extract_strings_from_text(content_str: str) -> List[str]:
    """Finds all Telethon & Pyrogram StringSessions inside text content, including hex_key:dc format."""
    results = []
    # 1. Line by line clean matching
    for line in content_str.splitlines():
        cleaned = line.strip().strip('"\' ,;{}[]')
        if not cleaned:
            continue
        # Standard Telethon StringSession
        if cleaned.startswith('1') and len(cleaned) >= 200 and ' ' not in cleaned:
            results.append(cleaned)
            continue
        # Pyrogram StringSession (v1 / v2)
        pyro_conv = pyrogram_string_to_telethon_string(cleaned)
        if pyro_conv:
            results.append(pyro_conv)
            continue
        # Raw AuthKey Hex format: <512_hex_chars>:<dc_id> or <dc_id>:<512_hex_chars>
        if ':' in cleaned:
            parts = cleaned.split(':')
            if len(parts) == 2:
                p1, p2 = parts[0].strip(), parts[1].strip()
                if len(p1) == 512 and p2.isdigit():
                    s = hex_auth_key_to_string_session(p1, int(p2))
                    if s:
                        results.append(s)
                        continue
                elif len(p2) == 512 and p1.isdigit():
                    s = hex_auth_key_to_string_session(p2, int(p1))
                    if s:
                        results.append(s)
                        continue
        # Bare 512 hex chars without DC (default to DC 5)
        if len(cleaned) == 512 and re.fullmatch(r'[0-9a-fA-F]{512}', cleaned):
            s = hex_auth_key_to_string_session(cleaned, 5)
            if s:
                results.append(s)
                continue

    # 2. Fallback regex search for embedded strings
    if not results:
        found = re.findall(r'\b(1[A-Za-z0-9_-]{200,})\b', content_str)
        results.extend(found)
        for tok in re.findall(r'(?<![A-Za-z0-9_+/=-])([A-Za-z0-9_+/=-]{345,380})(?![A-Za-z0-9_+/=-])', content_str):
            pyro_conv = pyrogram_string_to_telethon_string(tok)
            if pyro_conv:
                results.append(pyro_conv)

    # Remove duplicates preserving order
    return list(dict.fromkeys(results))

def _read_zip_entry(zf, name: str, pwd_bytes: Optional[bytes]) -> bytes:
    """Reads a ZIP entry, applying pwd_bytes if the entry is encrypted."""
    is_encrypted = bool(zf.getinfo(name).flag_bits & 0x1)
    if is_encrypted and pwd_bytes:
        return zf.read(name, pwd=pwd_bytes)
    if pwd_bytes:
        try:
            return zf.read(name)
        except RuntimeError:
            return zf.read(name, pwd=pwd_bytes)
    return zf.read(name)


_MAX_ARCHIVE_DEPTH = 3


def _dedup_extracted(entries: List[Tuple[str, str]]) -> List[Tuple[str, str]]:
    """Deduplicates extracted (label, session_string) pairs preserving first-seen order."""
    seen = set()
    unique: List[Tuple[str, str]] = []
    for label, s in entries:
        if s and s not in seen:
            seen.add(s)
            unique.append((label, s))
    return unique


def extract_sessions_from_zip(zip_bytes: bytes, zip_password: Optional[str] = None, _depth: int = 0) -> List[Tuple[str, str]]:
    """Extracts all .session, .txt, .json, nested .zip/.rar, and Nicegram tgnet.dat files inside a ZIP archive (supports AES/ZipCrypto)."""
    if _depth > _MAX_ARCHIVE_DEPTH:
        return []
    extracted = []
    pwd_bytes = zip_password.encode('utf-8') if zip_password else None
    zip_cls = pyzipper.AESZipFile if pyzipper is not None else zipfile.ZipFile
    try:
        with zip_cls(io.BytesIO(zip_bytes)) as zf:
            namelist = zf.namelist()
            # First, check for Nicegram tgnet.dat files
            nicegram_folders = set()
            for name in namelist:
                if name.endswith('/') or '__MACOSX' in name or name.startswith('.'):
                    continue
                lower_name = name.lower()
                if lower_name.endswith('tgnet.dat'):
                    try:
                        from services.nicegram_converter import extract_session_from_nicegram_tgnet
                        file_bytes = _read_zip_entry(zf, name, pwd_bytes)
                        s = extract_session_from_nicegram_tgnet(file_bytes)
                        if s:
                            # Try to find associated session.json in the same folder
                            parent_dir = os.path.dirname(name)
                            nicegram_folders.add(parent_dir)
                            label = os.path.basename(parent_dir) or "Nicegram Account"
                            json_path = os.path.join(parent_dir, "session.json").replace("\\", "/")
                            if json_path in namelist:
                                try:
                                    j_bytes = _read_zip_entry(zf, json_path, pwd_bytes)
                                    j_data = json.loads(j_bytes.decode('utf-8', errors='ignore'))
                                    acc_name = j_data.get("name") or ""
                                    acc_id = j_data.get("id") or ""
                                    if acc_name and acc_id:
                                        label = f"{label} ({acc_name} #{acc_id})"
                                    elif acc_name:
                                        label = f"{label} ({acc_name})"
                                    elif acc_id:
                                        label = f"{label} (#{acc_id})"
                                except Exception:
                                    pass
                            extracted.append((label, s))
                    except Exception as e:
                        logger.warning(f"Error reading Nicegram tgnet from zip ({name}): {e}")

            session_stems_by_dir = {}
            for name in namelist:
                if name.endswith('/') or '__MACOSX' in name or name.startswith('.'):
                    continue
                if name.lower().endswith('.session'):
                    pdir = os.path.dirname(name)
                    stem = os.path.splitext(os.path.basename(name))[0].lower()
                    session_stems_by_dir.setdefault(pdir, set()).add(stem)

            # Second, handle .session, nested archives, .txt, and .json
            for name in namelist:
                if name.endswith('/') or '__MACOSX' in name or name.startswith('.'):
                    continue
                parent_dir = os.path.dirname(name)
                if parent_dir in nicegram_folders:
                    continue

                try:
                    file_bytes = _read_zip_entry(zf, name, pwd_bytes)
                except Exception as e:
                    logger.warning(f"Error reading ZIP entry ({name}): {e}")
                    continue
                lower_name = name.lower()
                clean_name = os.path.basename(name) or name
                if lower_name.endswith('.session'):
                    s = extract_string_from_session_bytes(file_bytes)
                    if s:
                        extracted.append((clean_name, s))
                elif lower_name.endswith('.zip') and _depth < _MAX_ARCHIVE_DEPTH:
                    extracted.extend(extract_sessions_from_zip(file_bytes, zip_password=zip_password, _depth=_depth + 1))
                elif lower_name.endswith('.rar') and _depth < _MAX_ARCHIVE_DEPTH:
                    extracted.extend(extract_sessions_from_rar(file_bytes, rar_password=zip_password, _depth=_depth + 1))
                elif lower_name.endswith(('.txt', '.json')) and clean_name.lower() != '2fa.txt':
                    if lower_name.endswith('.json') and os.path.splitext(clean_name.lower())[0] in session_stems_by_dir.get(parent_dir, set()):
                        continue
                    try:
                        text = file_bytes.decode('utf-8', errors='ignore')
                        sessions = extract_strings_from_text(text)
                        for idx, s in enumerate(sessions):
                            label = f"{clean_name} #{idx+1}" if len(sessions) > 1 else clean_name
                            extracted.append((label, s))
                    except Exception:
                        pass
    except Exception as e:
        logger.warning(f"Error parsing ZIP session archive: {e}")
    return _dedup_extracted(extracted)


def _extract_rar_with_cli(rar_path: str, out_dir: str, rar_password: Optional[str] = None) -> bool:
    """Attempts to extract a .rar archive using 7z, unrar, or tar (7z/unrar prioritized for full RAR5 support)."""
    commands = []

    seven_z = shutil.which("7z")
    if not seven_z and os.name == "nt":
        for cand in (
            r"C:\Program Files\7-Zip\7z.exe",
            r"C:\Program Files (x86)\7-Zip\7z.exe",
            r"C:\Program Files (x86)\AOMEI Partition Assistant\7z.exe",
        ):
            if os.path.isfile(cand):
                seven_z = cand
                break
    if seven_z:
        cmd = [seven_z, "x", "-y", f"-o{out_dir}"]
        cmd.append(f"-p{rar_password}" if rar_password else "-p-")
        cmd.append(rar_path)
        commands.append(cmd)

    unrar_bin = shutil.which("unrar")
    if not unrar_bin and os.name == "nt":
        for cand in (
            r"C:\Program Files\WinRAR\UnRAR.exe",
            r"C:\Program Files (x86)\WinRAR\UnRAR.exe",
        ):
            if os.path.isfile(cand):
                unrar_bin = cand
                break
    if unrar_bin:
        cmd = [unrar_bin, "x", "-y"]
        cmd.append(f"-p{rar_password}" if rar_password else "-p-")
        cmd.extend([rar_path, out_dir])
        commands.append(cmd)

    if not rar_password and shutil.which("tar"):
        commands.append(["tar", "-xf", rar_path, "-C", out_dir])

    for cmd in commands:
        try:
            proc = subprocess.run(cmd, capture_output=True, timeout=60)
            if proc.returncode == 0 and any(os.scandir(out_dir)):
                return True
        except Exception:
            continue
    return False


def extract_sessions_from_rar(rar_bytes: bytes, rar_password: Optional[str] = None, _depth: int = 0) -> List[Tuple[str, str]]:
    """Extracts .session, Nicegram tgnet.dat, nested .zip/.rar, and StringSession .txt/.json files from a RAR archive."""
    if _depth > _MAX_ARCHIVE_DEPTH:
        return []
    extracted: List[Tuple[str, str]] = []
    try:
        with tempfile.TemporaryDirectory() as tmp_dir:
            rar_path = os.path.join(tmp_dir, "archive.rar")
            out_dir = os.path.join(tmp_dir, "extracted")
            os.makedirs(out_dir, exist_ok=True)
            with open(rar_path, "wb") as f:
                f.write(rar_bytes)

            if not _extract_rar_with_cli(rar_path, out_dir, rar_password=rar_password):
                logger.warning("Failed to extract RAR archive with available CLI extractors")
                return []

            all_files: List[str] = []
            for root_dir, _, filenames in os.walk(out_dir):
                for fn in sorted(filenames):
                    full_p = os.path.join(root_dir, fn)
                    norm_p = full_p.replace("\\", "/")
                    if "__MACOSX" in norm_p or fn.startswith("._"):
                        continue
                    all_files.append(full_p)

            nicegram_dirs = set()
            for fp in all_files:
                if os.path.basename(fp).lower() == "tgnet.dat":
                    try:
                        from services.nicegram_converter import extract_session_from_nicegram_tgnet
                        with open(fp, "rb") as f:
                            s = extract_session_from_nicegram_tgnet(f.read())
                        if s:
                            parent_dir = os.path.dirname(fp)
                            nicegram_dirs.add(parent_dir)
                            label = os.path.basename(parent_dir) or "Nicegram Account"
                            extracted.append((label, s))
                    except Exception as e:
                        logger.warning(f"Error reading Nicegram tgnet from rar ({fp}): {e}")

            session_stems_by_dir = {}
            for fp in all_files:
                if fp.lower().endswith(".session"):
                    parent_dir = os.path.dirname(fp)
                    stem = os.path.splitext(os.path.basename(fp))[0].lower()
                    session_stems_by_dir.setdefault(parent_dir, set()).add(stem)

            for fp in all_files:
                parent_dir = os.path.dirname(fp)
                if parent_dir in nicegram_dirs:
                    continue
                fn = os.path.basename(fp)
                lower_fn = fn.lower()
                if lower_fn.endswith(".session"):
                    try:
                        with open(fp, "rb") as f:
                            s = extract_string_from_session_bytes(f.read())
                        if s:
                            extracted.append((fn, s))
                    except Exception:
                        pass
                elif lower_fn.endswith(".zip") and _depth < _MAX_ARCHIVE_DEPTH:
                    try:
                        with open(fp, "rb") as f:
                            extracted.extend(extract_sessions_from_zip(f.read(), zip_password=rar_password, _depth=_depth + 1))
                    except Exception:
                        pass
                elif lower_fn.endswith(".rar") and _depth < _MAX_ARCHIVE_DEPTH:
                    try:
                        with open(fp, "rb") as f:
                            extracted.extend(extract_sessions_from_rar(f.read(), rar_password=rar_password, _depth=_depth + 1))
                    except Exception:
                        pass
                elif lower_fn.endswith((".txt", ".json")) and lower_fn != "2fa.txt":
                    if lower_fn.endswith(".json") and os.path.splitext(lower_fn)[0] in session_stems_by_dir.get(parent_dir, set()):
                        continue
                    try:
                        with open(fp, "r", encoding="utf-8", errors="ignore") as f:
                            text = f.read()
                        sessions = extract_strings_from_text(text)
                        for idx, s in enumerate(sessions):
                            label = f"{fn} #{idx+1}" if len(sessions) > 1 else fn
                            extracted.append((label, s))
                    except Exception:
                        pass
    except Exception as e:
        logger.warning(f"Error parsing RAR session archive: {e}")
    return _dedup_extracted(extracted)


def extract_sessions_from_file(filename: str, file_bytes: bytes, zip_password: Optional[str] = None) -> List[Tuple[str, str]]:
    """Universal parser that extracts list of (source_label, session_string) from any file type."""
    lower = filename.lower()
    clean_name = os.path.basename(filename) or filename

    # 1. ZIP Archive containing sessions (Telethon or Nicegram)
    if lower.endswith('.zip'):
        return extract_sessions_from_zip(file_bytes, zip_password=zip_password)

    # 1b. RAR Archive containing sessions
    if lower.endswith('.rar') or file_bytes.startswith((b'Rar!\x1a\x07\x00', b'Rar!\x1a\x07\x01\x00')):
        return extract_sessions_from_rar(file_bytes, rar_password=zip_password)

    # 2. Nicegram binary session (tgnet.dat)
    if lower.endswith('tgnet.dat') or lower.endswith('.dat'):
        try:
            from services.nicegram_converter import extract_session_from_nicegram_tgnet
            s = extract_session_from_nicegram_tgnet(file_bytes)
            if s:
                return [(clean_name, s)]
        except Exception:
            pass

    # 3. Direct Telethon .session SQLite file
    if lower.endswith('.session'):
        s = extract_string_from_session_bytes(file_bytes)
        if s:
            return [(clean_name, s)]
        return []

    # 3. Text or JSON file with StringSessions
    if lower.endswith(('.txt', '.json', '.csv')):
        try:
            text = file_bytes.decode('utf-8', errors='ignore')
            sessions = extract_strings_from_text(text)
            return [(f"{clean_name} #{i+1}" if len(sessions) > 1 else clean_name, s) for i, s in enumerate(sessions)]
        except Exception:
            return []

    # 4. Unknown extension: attempt SQLite session first, then text
    s = extract_string_from_session_bytes(file_bytes)
    if s:
        return [(clean_name, s)]

    try:
        text = file_bytes.decode('utf-8', errors='ignore')
        sessions = extract_strings_from_text(text)
        if sessions:
            return [(f"{clean_name} #{i+1}" if len(sessions) > 1 else clean_name, s) for i, s in enumerate(sessions)]
    except Exception:
        pass

    return []
