"""ZIM content manager: search the Kiwix catalog, download with resume, register in library.xml.

Registration is done in pure Python (no kiwix-manage needed) so the paths written
into library.xml are exactly the ones the kiwix container sees: /data/zim/<file>.
"""
import errno
import hashlib
import os
import shutil
import threading
import time
import urllib.error
import urllib.parse
import urllib.request
import uuid
import xml.etree.ElementTree as ET

import jobs

ZIM_DIR = os.environ.get("ZIM_DIR", "/data/zim")
LIBRARY = os.path.join(ZIM_DIR, "library.xml")
CATALOG = os.environ.get("KIWIX_CATALOG", "https://opds.library.kiwix.org/catalog/v2/entries")
DOWNLOAD_DOMAIN = "download.kiwix.org"   # real links use lb.download.kiwix.org (a load balancer)
MIN_FREE = 2 * 1024 ** 3     # always leave 2 GiB free
GONE = {404, 410}            # the server has no such file: asking again will not help
DRIVE_FULL = {errno.ENOSPC, errno.EDQUOT}
DRIVE_BAD = {errno.EROFS, errno.EACCES, errno.EIO}     # cannot be written at all
_lib_lock = threading.Lock()

# Presets look up the newest version at click time, so no dated URLs live here.
# Entries are (catalog name, flavour or None). Kiwix publishes one *name* in several flavours
# (e.g. wikipedia_en_all as nopic / mini / maxi), so the flavour picks the variant.
# Names verified against the live catalog on 2026-11-08 (the first seven) and 2026-11-15 (the rest);
# sizes are approximate. wikiHow is not in the Kiwix catalog any more, so there is no pack for it.
PRESETS = [
    {"id": "starter", "title": "Starter kit",
     "desc": "About 1.2 GB: a 100-article Wikipedia sampler plus medical, water, food and disaster guides.",
     "items": [("wikipedia_en_100", None), ("zimgit-medicine_en", None), ("zimgit-water_en", None),
               ("zimgit-food-preparation_en", None), ("zimgit-post-disaster_en", None)]},
    {"id": "wikipedia_compact", "title": "Wikipedia, compact",
     "desc": "About 14 GB: the opening section of every English article, no images.",
     "items": [("wikipedia_en_all", "mini")]},
    {"id": "wikipedia_full", "title": "Wikipedia, full text",
     "desc": "About 53 GB: every English article in full, no images.",
     "items": [("wikipedia_en_all", "nopic")]},
    {"id": "repair", "title": "Repair & DIY",
     "desc": "About 3.6 GB: iFixit repair guides.",
     "items": [("ifixit_en_all", None)]},
    {"id": "medical", "title": "Medical reference",
     "desc": "About 5.5 GB: Wikipedia medicine, MDWiki, MedlinePlus, NHS medicines, military and field "
             "medicine, and a vet reference for animals.",
     "items": [("wikipedia_en_medicine", "nopic"), ("mdwiki_en_all", "maxi"), ("medlineplus.gov_en_all", None),
               ("nhs.uk_en_medicines", None), ("zimgit-medicine_en", None),
               ("irp.fas.org_en_military-medicine", None), ("wikivet.net_en_all", "maxi")]},
    {"id": "preparedness", "title": "Preparedness",
     "desc": "About 6 GB: Ready.gov and a self-reliance library.",
     "items": [("ready.gov_en_all", None), ("lrnselfreliance_en_all", None)]},
    {"id": "reference", "title": "Reference shelf",
     "desc": "About 18 GB: Wikibooks and Wiktionary, no images.",
     "items": [("wikibooks_en_all", "nopic"), ("wiktionary_en_all", "nopic")]},
    {"id": "skills", "title": "Practical skills Q&A",
     "desc": "About 3.9 GB: answered questions on home repair, gardening, car mechanics, cooking, "
             "the outdoors, woodworking and living with less.",
     "items": [("diy.stackexchange.com_en_all", None), ("gardening.stackexchange.com_en_all", None),
               ("mechanics.stackexchange.com_en_all", None), ("cooking.stackexchange.com_en_all", None),
               ("outdoors.stackexchange.com_en_all", None), ("woodworking.stackexchange.com_en_all", None),
               ("sustainability.stackexchange.com_en_all", None)]},
    {"id": "electronics", "title": "Radio & electronics Q&A",
     "desc": "About 5 GB: answered questions on ham radio, electronics, Raspberry Pi, Arduino and 3D printing.",
     "items": [("ham.stackexchange.com_en_all", None), ("electronics.stackexchange.com_en_all", None),
               ("raspberrypi.stackexchange.com_en_all", None), ("arduino.stackexchange.com_en_all", None),
               ("3dprinting.stackexchange.com_en_all", None)]},
    {"id": "homestead", "title": "Homestead & low-tech",
     "desc": "About 1.9 GB: Appropedia, the CD3WD development library, energypedia (off-grid power) and knots.",
     "items": [("appropedia_en_all", "maxi"), ("cd3wdproject.org_en_all", None),
               ("energypedia_en_all", "nopic"), ("zimgit-knots_en", None)]},
    {"id": "army", "title": "Army manuals",
     "desc": "About 8.2 GB: US Army field manuals and publications.",
     "items": [("armypubs_en_all", None)]},
    {"id": "videos", "title": "Preparedness videos",
     "desc": "About 15.6 GB: video channels on prepping, food storage, winter and bug-out planning.",
     "items": [("urban-prepper_en_all", None), ("trueprepper.com_en_all", None), ("s2underground_en_all", None),
               ("canadian-prepper_en_winterprepping", None), ("canadian-prepper_en_preppingfood", None),
               ("canadian-prepper_en_bugoutconcepts", None)]},
]
# Too big for the deck: Gutenberg is 221 GB (the smaller gutenberg_en_lcc-* slices are fine),
# the Survivor Library 220 GB.
NEVER_OFFER = {"gutenberg_en_all", "survivorlibrary.com_en_all"}


# ---------- catalog ----------

def _local(tag):
    return tag.rsplit("}", 1)[-1]


def _child_text(el, name):
    for c in el:
        if _local(c.tag) == name:
            return (c.text or "").strip()
    return ""


def parse_opds(data):
    """Parse a Kiwix OPDS (Atom) feed into plain dicts. Tolerant of missing fields."""
    out = []
    for entry in ET.fromstring(data):
        if _local(entry.tag) != "entry":
            continue
        url, size = "", 0
        for c in entry:
            if _local(c.tag) == "link" and c.get("type") == "application/x-zim":
                url = c.get("href", "")
                if url.endswith(".meta4"):
                    url = url[:-len(".meta4")]
                size = int(c.get("length") or 0)
        if not url:
            continue
        flavour = _child_text(entry, "flavour")
        title = _child_text(entry, "title")
        nested = {}   # <author><name>..</name></author>, <publisher><name>..</name></publisher>
        for c in entry:
            if _local(c.tag) in ("author", "publisher"):
                nested[_local(c.tag)] = _child_text(c, "name")
        out.append({
            "title": f"{title} ({flavour})" if flavour else title,   # variants share one title
            "name": _child_text(entry, "name"),
            "flavour": flavour,
            "tags": _child_text(entry, "tags"),
            "category": _child_text(entry, "category"),
            "creator": nested.get("author", ""),
            "publisher": nested.get("publisher", ""),
            "description": _child_text(entry, "summary"),
            "language": _child_text(entry, "language"),
            "date": _child_text(entry, "updated")[:10],
            "articleCount": _child_text(entry, "articleCount"),
            "mediaCount": _child_text(entry, "mediaCount"),
            "size": size,
            "url": url,
        })
    return out


def _catalog_get(**params):
    qs = urllib.parse.urlencode({k: v for k, v in params.items() if v not in (None, "")})
    req = urllib.request.Request(f"{CATALOG}?{qs}", headers={"User-Agent": "pi-nomad"})
    with urllib.request.urlopen(req, timeout=20) as r:
        return parse_opds(r.read())


def _mark_installed(entries):
    """Tell the pages which catalog entries are already on the deck."""
    for e in entries:
        name = os.path.basename(urllib.parse.urlparse(e.get("url", "")).path)
        e["installed"] = bool(name) and os.path.exists(os.path.join(ZIM_DIR, name))
    return entries


def search(q="", lang="eng", count=20):
    return _mark_installed([e for e in _catalog_get(q=q, lang=lang, count=count) if e["name"] not in NEVER_OFFER])


def resolve_preset(preset_id):
    p = next((p for p in PRESETS if p["id"] == preset_id), None)
    if not p:
        raise KeyError(preset_id)
    found, missing = [], []
    for name, flavour in p["items"]:
        try:
            hits = _catalog_get(name=name, count=10)
        except Exception:
            hits = []
        hits = [h for h in hits if h["name"] == name and (flavour is None or h["flavour"] == flavour)]
        if hits:
            found.append(hits[0])
        else:
            missing.append(f"{name} ({flavour})" if flavour else name)
    return {"preset": p["title"], "entries": _mark_installed(found), "missing": missing}


# ---------- library.xml ----------

def _read_library():
    try:
        root = ET.parse(LIBRARY).getroot()
    except (FileNotFoundError, ET.ParseError):
        root = ET.Element("library", version="20110515")
    return root


def _write_library(root):
    tmp = LIBRARY + ".tmp"
    try:
        before = int(os.path.getmtime(LIBRARY))
    except OSError:
        before = 0
    ET.ElementTree(root).write(tmp, encoding="UTF-8", xml_declaration=True)
    os.replace(tmp, LIBRARY)   # atomic, so kiwix-serve never reads a half-written file
    # kiwix-serve reloads only when the whole-second mtime increases, so a second write
    # within the same second would otherwise never be noticed.
    st = os.stat(LIBRARY)
    if int(st.st_mtime) <= before:
        os.utime(LIBRARY, (st.st_atime, before + 1))


def zim_uuid(path):
    """A ZIM header is: magic(4) version(4) uuid(16) ..."""
    with open(path, "rb") as f:
        head = f.read(24)
    if len(head) < 24 or head[:4] != b"ZIM\x04":
        raise ValueError(f"{os.path.basename(path)} is not a valid ZIM file")
    return str(uuid.UUID(bytes=head[8:24]))


def register(path, meta=None):
    meta = meta or {}
    attrs = {
        "id": zim_uuid(path),
        "path": path,
        "title": meta.get("title") or os.path.basename(path)[:-4],
        "description": meta.get("description", ""),
        "language": meta.get("language", ""),
        "name": meta.get("name", ""),
        "flavour": meta.get("flavour", ""),
        "tags": meta.get("tags", ""),
        "category": meta.get("category", ""),
        "creator": meta.get("creator", ""),
        "publisher": meta.get("publisher", ""),
        "date": meta.get("date", ""),
        # Attribute names verified against libkiwix 14.2.1 Book::updateFromXml; size is KiB.
        "size": str(os.path.getsize(path) // 1024),
        "articleCount": str(meta.get("articleCount", "")),
        "mediaCount": str(meta.get("mediaCount", "")),
    }
    with _lib_lock:
        root = _read_library()
        for b in list(root):
            if b.get("path") == path or b.get("id") == attrs["id"]:
                root.remove(b)
        ET.SubElement(root, "book", {k: v for k, v in attrs.items() if v})
        _write_library(root)


def unregister(path):
    with _lib_lock:
        root = _read_library()
        for b in list(root):
            if b.get("path") == path:
                root.remove(b)
        _write_library(root)


def rescan():
    """Add ZIMs copied in by hand and drop library entries whose file is gone."""
    added = 0
    with _lib_lock:
        root = _read_library()
        for b in list(root):
            if not os.path.exists(b.get("path", "")):
                root.remove(b)
        _write_library(root)
        known = {b.get("path") for b in root}
    for f in os.listdir(ZIM_DIR):
        p = os.path.join(ZIM_DIR, f)
        if f.endswith(".zim") and p not in known:
            try:
                register(p)
                added += 1
            except ValueError:
                pass
    return added


def _sized(folder, ext):
    """Name and size of each file with this ending; a file deleted mid-listing is skipped."""
    out = []
    try:
        names = sorted(f for f in os.listdir(folder) if f.endswith(ext))
    except OSError:
        return out
    for f in names:
        try:
            out.append({"name": f, "size": os.path.getsize(os.path.join(folder, f))})
        except OSError:
            pass
    return out


def list_zims():
    return _sized(ZIM_DIR, ".zim")


def delete(filename):
    if os.path.basename(filename) != filename or not filename.endswith(".zim"):
        raise ValueError("bad file name")
    path = os.path.join(ZIM_DIR, filename)
    unregister(path)
    os.remove(path)


# ---------- downloading ----------

def _safe_filename(url):
    u = urllib.parse.urlparse(url)
    host = u.hostname or ""
    if u.scheme != "https" or not (host == DOWNLOAD_DOMAIN or host.endswith("." + DOWNLOAD_DOMAIN)):
        raise ValueError("Only https://download.kiwix.org links are allowed")
    name = os.path.basename(u.path)
    if not name.endswith(".zim") or name != urllib.parse.unquote(name) or name.startswith("."):
        raise ValueError("URL does not point at a .zim file")
    return name


def _published_sha256(url):
    """The checksum Kiwix publishes next to every ZIM (<url>.sha256), or None if unavailable."""
    try:
        req = urllib.request.Request(url + ".sha256", headers={"User-Agent": "pi-nomad"})
        with urllib.request.urlopen(req, timeout=20) as r:
            word = r.read(200).decode("ascii", "replace").split()[0].lower()
    except (urllib.error.URLError, OSError, ValueError, IndexError):
        return None
    return word if len(word) == 64 and all(c in "0123456789abcdef" for c in word) else None


def _file_sha256(path, job):
    """SHA-256 of a file, or None if the job is cancelled part way."""
    h = hashlib.sha256()
    with open(path, "rb") as f:
        while True:
            if job.cancel.is_set():
                return None
            chunk = f.read(4 << 20)
            if not chunk:
                return h.hexdigest()
            h.update(chunk)


def _resumed_note(attempt):
    """What the job says once data is flowing: nothing, or that it picked up after a drop."""
    return "Resumed after a dropped connection" if attempt else ""


def _is_whole(part, have, error):
    """After a 416 ("nothing past byte N"): is the .part file the whole download? If not, it is removed.

    The server only says this when we already have at least the full size. That happens when the
    power went off after the last byte but before the file was checked and renamed. The exact size
    comes from the server ("Content-Range: bytes */70179585"); the catalog's size is rounded up.
    """
    size = (error.headers.get("Content-Range") or "").rpartition("/")[2]
    if size.isdigit() and have > int(size):       # longer than the real file, so not a copy of it
        os.remove(part)
        return False
    return True


def _download(job, url, meta, retries=6):
    name = _safe_filename(url)
    dest = os.path.join(ZIM_DIR, name)
    part = dest + ".part"
    if os.path.exists(dest):
        raise ValueError(f"{name} is already installed")
    expect = int(meta.get("size") or 0)
    held = os.path.getsize(part) if os.path.exists(part) else 0      # already on the drive, so not needed again
    if expect and shutil.disk_usage(ZIM_DIR).free + held < expect + MIN_FREE:
        raise OSError("Not enough free space for this download")
    attempt = 0
    while True:
        have = os.path.getsize(part) if os.path.exists(part) else 0
        req = urllib.request.Request(url, headers={"User-Agent": "pi-nomad"})
        if have:
            req.add_header("Range", f"bytes={have}-")
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                if r.status == 206:
                    job.total = have + int(r.headers.get("Content-Length") or 0)
                else:                      # server ignored Range: start over
                    have = 0
                    job.total = int(r.headers.get("Content-Length") or expect)
                job.done = have
                job.message = _resumed_note(attempt)      # replaces "Connection lost, retrying" once it is back
                with open(part, "ab" if have else "wb") as f:
                    while True:
                        if job.cancel.is_set():
                            return
                        chunk = r.read(1 << 20)
                        if not chunk:
                            break
                        f.write(chunk)
                        job.done += len(chunk)
            if job.total and job.done < job.total:
                raise OSError("connection closed early")
            break
        except (urllib.error.URLError, OSError, TimeoutError) as e:
            code = getattr(e, "code", None)       # set when the server did answer, with an error
            if code == 416 and have:
                if _is_whole(part, have, e):
                    job.done = job.total = have
                    break
                continue                          # start again from nothing
            if code in GONE:
                raise ValueError("The download server no longer has this file. "
                                 "Look the library up again to get the newest version.") from None
            if e.errno in DRIVE_FULL:
                raise OSError("The drive is full. Free some space and press Download again: "
                              "it carries on from where it stopped.") from None
            if e.errno in DRIVE_BAD:
                raise OSError(f"The drive cannot be written to ({e.strerror}).") from None
            attempt += 1
            if attempt > retries or job.cancel.is_set():
                raise
            why = f"The download server had a problem ({code})" if code else "Connection lost"
            job.message = f"{why}, retrying ({attempt}/{retries})"
            time.sleep(min(30, 2 ** attempt))   # off-grid links drop; resume from the .part file
    # A resumed download on a poor link is exactly where a file gets damaged, and a damaged
    # ZIM fails later in confusing ways. No published checksum (or no internet) = not checked.
    job.message = "Checking the download"
    want = _published_sha256(url)
    if want:
        got = _file_sha256(part, job)
        if got is None:
            return
        if got != want:
            os.remove(part)
            raise ValueError("The download was damaged on the way (checksum mismatch). Try it again.")
    job.message = "Registering"
    os.replace(part, dest)
    register(dest, meta)
    job.message = ""


def start_download(url, meta):
    name = _safe_filename(url)            # validate before queueing
    part = os.path.join(ZIM_DIR, name + ".part")

    def run(job):
        try:
            _download(job, url, meta)
        finally:                          # Cancel means abandon; only dropped connections resume
            if job.cancel.is_set() and os.path.exists(part):
                os.remove(part)

    return jobs.start("zim", meta.get("title") or name, run)
