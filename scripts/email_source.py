#!/usr/bin/env python3
"""Read and parse journal alert mail from Gmail over read-only IMAP.

The module deliberately keeps only normalized article metadata in memory.  Raw
messages are never written to disk by the tracker.
"""

from __future__ import annotations

import base64
import email
import email.header
import email.message
import email.policy
import hashlib
import html
import imaplib
import re
import urllib.parse
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.parser import BytesParser
from email.utils import parsedate_to_datetime
from html.parser import HTMLParser
from typing import Any, Callable, Iterable, Optional


DOI_RE = re.compile(r"10\.\d{4,9}/[-._;()/:A-Z0-9]+", re.IGNORECASE)
SPACE_RE = re.compile(r"\s+")
BOILERPLATE = re.compile(
    r"(?:manage (?:(?:your|my) )?alerts|unsubscribe|privacy policy|terms and conditions|view in browser|read now|click here to read|read the full issue(?: on sciencedirect)?)",
    re.IGNORECASE,
)
URL_LIKE_TITLE = re.compile(
    r"^(?:https?://)?(?:www\.)?(?:[a-z0-9](?:[a-z0-9-]{0,62}[a-z0-9])?\.)+[a-z]{2,63}"
    r"(?::\d{1,5})?(?:/[^\s]*)?$",
    re.IGNORECASE,
)
OPEN_ACCESS_LABEL = re.compile(r"^open[\s-]+access(?:\s*[-|:]\s*(?:research|review|original|full)\s+article|\s+article)?$", re.I)
ARTICLE_TYPE_LABEL = re.compile(r"^(?:research|review|original|full)\s+article$", re.I)
SAGE_TYPE_LABEL = re.compile(r"^(?:article|manuscript|(?:research|review|original|full)\s+article)$", re.I)
APA_METADATA = re.compile(
    r"^(?P<authors>.+?)\s+[-–—]\s+(?P<date>\d{1,2}/\d{1,2}/\d{4})"
    r"\s+[-–—]\s+Volume\s+(?P<volume>\d+),\s*Issue\s+(?P<issue>\d+)\b", re.I,
)


def clean_text(value: Any) -> str:
    if value is None:
        return ""
    value = html.unescape(str(value)).replace("\xa0", " ")
    value = re.sub(r"<\s*br\s*/?>", "\n", value, flags=re.IGNORECASE)
    value = re.sub(r"<[^>]+>", " ", value)
    return SPACE_RE.sub(" ", value).strip()


def normalize_doi(value: str) -> str:
    match = DOI_RE.search(urllib.parse.unquote(value or ""))
    return match.group(0).rstrip(".,;)]}").lower() if match else ""


def normalize_title(value: str) -> str:
    return re.sub(r"[^a-z0-9]", "", clean_text(value).casefold())


def extract_publication_date(value: str) -> tuple[str, str]:
    text = clean_text(value)
    patterns = (
        (r"\b(\d{1,2}\s+[A-Za-z]{3,9}\s+(?:19|20)\d{2})\b", "%d %B %Y"),
        (r"\b([A-Za-z]{3,9}\s+\d{1,2},\s+(?:19|20)\d{2})\b", "%B %d, %Y"),
    )
    for pattern, fmt in patterns:
        match = re.search(pattern, text)
        if not match:
            continue
        raw = match.group(1)
        for candidate_fmt in (fmt, fmt.replace("%B", "%b")):
            try:
                return datetime.strptime(raw, candidate_fmt).date().isoformat(), raw
            except ValueError:
                pass
    return "", ""


def decode_header(value: str) -> str:
    parts = []
    for fragment, charset in email.header.decode_header(value or ""):
        if isinstance(fragment, bytes):
            parts.append(fragment.decode(charset or "utf-8", errors="replace"))
        else:
            parts.append(fragment)
    return "".join(parts).strip()


def sender_address(value: str) -> str:
    match = re.search(r"<([^>]+)>", value or "")
    return (match.group(1) if match else value or "").strip().casefold()


@dataclass
class MailMessage:
    identity: str
    folder: str
    received_at: datetime
    sender: str
    subject: str
    html_body: str
    text_body: str


def _body_parts(message: email.message.Message) -> tuple[str, str]:
    html_body = ""
    text_body = ""
    if message.is_multipart():
        for part in message.walk():
            if part.is_multipart() or part.get_content_disposition() == "attachment":
                continue
            content_type = part.get_content_type().casefold()
            payload = part.get_payload(decode=True)
            if payload is None:
                raw = part.get_payload()
                payload = raw.encode("utf-8", errors="replace") if isinstance(raw, str) else b""
            charset = part.get_content_charset() or "utf-8"
            value = payload.decode(charset, errors="replace")
            if content_type == "text/html" and len(value) > len(html_body):
                html_body = value
            elif content_type == "text/plain" and len(value) > len(text_body):
                text_body = value
    else:
        payload = message.get_payload(decode=True) or b""
        value = payload.decode(message.get_content_charset() or "utf-8", errors="replace")
        if message.get_content_type().casefold() == "text/html":
            html_body = value
        else:
            text_body = value
    return html_body, text_body


def parse_rfc822(raw: bytes, folder: str, received_at: datetime, identity: str = "") -> MailMessage:
    message = BytesParser(policy=email.policy.default).parsebytes(raw)
    html_body, text_body = _body_parts(message)
    header_identity = decode_header(message.get("Message-ID", ""))
    identity = identity or header_identity or hashlib.sha256(raw).hexdigest()
    return MailMessage(
        identity=identity,
        folder=folder,
        received_at=received_at.astimezone(timezone.utc),
        sender=sender_address(decode_header(message.get("From", ""))),
        subject=decode_header(message.get("Subject", "")),
        html_body=html_body,
        text_body=text_body,
    )


def _imap_date(value: datetime) -> str:
    return value.strftime("%d-%b-%Y")


def _parse_internaldate(value: bytes) -> Optional[datetime]:
    match = re.search(rb'INTERNALDATE\s+"([^"]+)"', value, flags=re.IGNORECASE)
    if not match:
        return None
    try:
        parsed = parsedate_to_datetime(match.group(1).decode("ascii", errors="replace"))
    except (TypeError, ValueError, OverflowError):
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed.astimezone(timezone.utc)


def _folder_name(raw: bytes) -> tuple[str, str]:
    text = raw.decode("utf-8", errors="replace")
    flags = text.partition(")")[0].casefold()
    quoted = re.findall(r'"((?:[^"\\]|\\.)*)"', text)
    name = quoted[-1].replace('\\"', '"') if quoted else text.rsplit(" ", 1)[-1]
    try:
        name = imaplib.IMAP4._mode_utf7.decode(name)
    except Exception:
        pass
    return name, flags


def discover_folders(mail: Any) -> list[str]:
    response, rows = mail.list()
    if response != "OK":
        raise RuntimeError("Gmail LIST failed")
    folders = ["INBOX"]
    for row in rows or []:
        if not isinstance(row, bytes):
            continue
        name, flags = _folder_name(row)
        if "\\junk" in flags and name not in folders:
            folders.append(name)
    return folders


def _fetch_uid(mail: Any, uid: bytes, folder: str) -> Optional[MailMessage]:
    response, data = mail.uid("fetch", uid, "(INTERNALDATE BODY.PEEK[] X-GM-MSGID)")
    if response != "OK":
        return None
    header_bytes = b""
    body_bytes = b""
    for item in data or []:
        if isinstance(item, tuple):
            if isinstance(item[0], bytes):
                header_bytes += item[0]
            if isinstance(item[1], bytes):
                body_bytes += item[1]
    received_at = _parse_internaldate(header_bytes)
    if not received_at or not body_bytes:
        return None
    gm_match = re.search(rb"X-GM-MSGID\s+(\d+)", header_bytes)
    identity = gm_match.group(1).decode("ascii") if gm_match else ""
    return parse_rfc822(body_bytes, folder, received_at, identity)


def fetch_messages(
    username: str,
    app_password: str,
    start: datetime,
    end: datetime,
    host: str = "imap.gmail.com",
    port: int = 993,
    max_messages: int = 500,
    client_factory: Callable[..., Any] = imaplib.IMAP4_SSL,
) -> tuple[list[MailMessage], dict[str, Any]]:
    """Fetch a bounded date range using read-only IMAP selects."""
    if not username or not app_password:
        raise RuntimeError("Gmail credentials are missing")
    mail = client_factory(host, port)
    try:
        mail.login(username, app_password.replace(" ", ""))
        folders = discover_folders(mail)
        messages: list[MailMessage] = []
        stats = {"folders": [], "candidate_count": 0, "duplicate_count": 0, "read_errors": 0}
        seen: set[str] = set()
        for folder in folders:
            response, _ = mail.select(folder, readonly=True)
            if response != "OK":
                stats["folders"].append({"name": folder, "status": "error", "error": "SELECT failed"})
                continue
            # Expand the server-side date search by a day, then use INTERNALDATE
            # for the exact half-open Asia/Shanghai window in the caller.
            response, data = mail.uid(
                "search", None,
                f'(SINCE "{_imap_date(start - timedelta(days=1))}" '
                f'BEFORE "{_imap_date(end + timedelta(days=1))}")',
            )
            if response != "OK":
                stats["folders"].append({"name": folder, "status": "error", "error": "SEARCH failed"})
                continue
            uids = (data[0].split() if response == "OK" and data else [])[:max_messages]
            folder_stat = {"name": folder, "status": "ok", "candidates": len(uids), "in_window": 0}
            stats["candidate_count"] += len(uids)
            for uid in uids:
                try:
                    item = _fetch_uid(mail, uid, folder)
                except Exception:
                    item = None
                if not item:
                    stats["read_errors"] += 1
                    folder_stat["read_errors"] = folder_stat.get("read_errors", 0) + 1
                    folder_stat["status"] = "partial"
                    continue
                if not (start <= item.received_at < end):
                    continue
                folder_stat["in_window"] += 1
                if item.identity in seen:
                    stats["duplicate_count"] += 1
                    continue
                seen.add(item.identity)
                messages.append(item)
            stats["folders"].append(folder_stat)
        return messages, stats
    finally:
        try:
            mail.logout()
        except Exception:
            pass


class AnchorParser(HTMLParser):
    """Keep visible line boundaries and each link's position in the message."""
    BLOCKS = {"p", "div", "tr", "td", "li", "br", "h1", "h2", "h3", "h4", "section", "article"}

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.anchors = []
        self.parts = []
        self.active = None
        self.skip = 0
        self.open_access_positions = []
        self.preformatted = 0
        self.headings = []
        self.heading_ranges = []
        self.heading_levels = {}
        self.list_items = []
        self.list_start = None

    def handle_starttag(self, tag, attrs):
        if tag in {"head", "script", "style"}:
            self.skip += 1
        if self.skip:
            return
        if any(
            OPEN_ACCESS_LABEL.fullmatch(clean_text(dict(attrs).get(name, "")))
            for name in ("alt", "aria-label", "title")
        ):
            self.open_access_positions.append(len(self.parts))
        if tag in {"h1", "h2", "h3", "h4"}:
            self.heading_levels[len(self.parts)] = int(tag[1])
            self.headings.append(len(self.parts))
        if tag == "li":
            self.list_start = len(self.parts)
        if tag == "pre":
            self.preformatted += 1
        if tag in self.BLOCKS:
            self.parts.append("\n")
        if tag == "a":
            self.active = (dict(attrs).get("href", "") or "", len(self.parts))

    def handle_data(self, data):
        if not self.skip:
            # Source wrapping is whitespace, not a visible author/summary boundary.
            self.parts.append(data if self.preformatted else SPACE_RE.sub(" ", data))

    def handle_endtag(self, tag):
        if tag in {"head", "script", "style"}:
            self.skip = max(0, self.skip - 1)
            return
        if self.skip:
            return
        if tag == "pre":
            self.preformatted = max(0, self.preformatted - 1)
        if tag in {"h1", "h2", "h3", "h4"} and self.headings:
            self.heading_ranges.append((self.headings[-1], len(self.parts)))
        if tag == "li" and self.list_start is not None:
            self.list_items.append((self.list_start, len(self.parts)))
            self.list_start = None
        if tag == "a" and self.active:
            url, start = self.active
            self.anchors.append((url, clean_text("".join(self.parts[start:])), start, len(self.parts)))
            self.active = None
        if tag in self.BLOCKS:
            self.parts.append("\n")


class WileyAlertParser(AnchorParser):
    """Retain Wiley's issue-item and author containers, including leading badges."""

    def __init__(self) -> None:
        super().__init__()
        self.divs = []
        self.items = []
        self.author_blocks = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "div":
            self.divs.append((len(self.parts), set((dict(attrs).get("class") or "").split())))

    def handle_endtag(self, tag):
        if tag == "div" and self.divs:
            start, classes = self.divs.pop()
            if "issue-item" in classes:
                self.items.append((start, len(self.parts)))
            if "comma__list" in classes:
                self.author_blocks.append((start, len(self.parts)))
        super().handle_endtag(tag)


class NatureAlertParser(AnchorParser):
    """Keep article cells and the title, summary and byline spans they contain."""

    def __init__(self) -> None:
        super().__init__()
        self.cells = []
        self.spans = []
        self.subheadings = []
        self.active_cells = []
        self.active_spans = []

    def handle_starttag(self, tag, attrs):
        super().handle_starttag(tag, attrs)
        if tag == "td":
            self.active_cells.append(len(self.parts))
        elif tag == "span":
            style = dict(attrs).get("style") or ""
            size = re.search(r"font-size\s*:\s*(10|12|14|16|18)px", style, re.I)
            self.active_spans.append((len(self.parts), size[1] if size else ""))

    def handle_endtag(self, tag):
        if tag == "h3" and self.headings:
            self.subheadings.append((self.headings[-1], len(self.parts)))
        if tag == "td" and self.active_cells:
            self.cells.append((self.active_cells.pop(), len(self.parts)))
        elif tag == "span" and self.active_spans:
            start, size = self.active_spans.pop()
            self.spans.append((start, len(self.parts), size))
        super().handle_endtag(tag)


def _block_metadata(publisher: str, block: str) -> tuple[str, str]:
    """Read the publisher's byline position; never validate personal names."""
    lines = [clean_text(line) for line in block.splitlines() if clean_text(line)]
    if publisher == "Elsevier":
        marker = next((index for index, line in enumerate(lines)
                       if re.match(r"^(?:Available Online|Article Number)\b", line, re.I)), None)
        if marker is not None:
            lines = lines[marker + 1:]
    content = []
    for line in lines:
        if (line.startswith("|") or BOILERPLATE.search(line)
                or (publisher == "SAGE" and re.search(r"OnlineFirst|Online First", line, re.I))
                or re.match(
                r"^(?:Read article|New Articles in Press|First Published|Version of Record|"
                r"Online Version|You are receiving|To update|Published Online|e\d{4,})\b", line, re.I)):
            break
        if (OPEN_ACCESS_LABEL.fullmatch(line) or ARTICLE_TYPE_LABEL.fullmatch(line)
                or re.fullmatch(r"Editorial|Book Review|Correction|Regular Articles", line, re.I)
                or re.match(r"^(?:Available Online|Article Number)\b", line, re.I)):
            continue
        content.append(line)
    if not content:
        return "", ""
    if publisher == "Nature":
        # Legacy cards place the summary before the byline. Modern cards use
        # explicit summary/byline spans in _parse_nature_alert.
        return (content[-1], " ".join(content[:-1])) if len(content) > 1 else ("", content[0])
    if publisher == "Taylor & Francis":
        # This template puts a byline directly after the title/OA badge,
        # followed by the summary paragraph.
        if content[0].casefold().startswith("abstract"):
            return "", re.sub(r"^Abstract\s*:?\s*", "", " ".join(content), flags=re.I)
        return content[0], " ".join(content[1:])
    # Elsevier has publication/article-number rows before the byline;
    # Wiley and Cambridge have publication/citation rows after it.
    return " ".join(content), ""


def _has_open_access_label(block: str) -> bool:
    return any(OPEN_ACCESS_LABEL.fullmatch(clean_text(line)) for line in block.splitlines())


def _open_access_prelude_start(parts: list[str], start: int, end: int, markers: list[int]) -> Optional[int]:
    """Find an article-type heading followed only by an OA badge before a title."""
    for position in range(end - 1, start - 1, -1):
        if not ARTICLE_TYPE_LABEL.fullmatch(clean_text(parts[position])):
            continue
        suffix = clean_text("".join(parts[position + 1:end]))
        if OPEN_ACCESS_LABEL.fullmatch(suffix) or (not suffix and any(position < marker < end for marker in markers)):
            return position
    return None


def _article(journal: str, publisher: str, title: str, url: str, authors: str, snippet: str, received: datetime, doi: str = "") -> dict[str, Any]:
    title = clean_text(title)
    url = url.strip()  # HTMLParser already decoded href entities.
    doi = normalize_doi(doi) or normalize_doi(f"{url} {title}")
    stable = doi or url or f"{journal}|{title}"
    published, publication_text = extract_publication_date(snippet)
    return {
        "id": hashlib.sha256(stable.encode("utf-8")).hexdigest()[:20],
        "title": title,
        "url": url,
        "guid": doi or url,
        "doi": doi,
        "authors_text": clean_text(authors),
        "authors": [clean_text(part) for part in re.split(r",|\s+and\s+|\s*&\s*", authors) if clean_text(part)],
        "abstract": clean_text(snippet),
        "abstract_source": "email" if clean_text(snippet) else "",
        "published": published,
        "publication_text": publication_text,
        "feed_timestamp": received.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "date_precision": "time",
        "journal": journal or publisher,
        "journal_id": re.sub(r"[^a-z0-9]+", "-", (journal or publisher).casefold()).strip("-") or "email",
        "publisher": publisher,
        "volume": "",
        "issue": "",
        "pages": "",
        "type": "journal-article",
        "first_seen": received.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "last_seen": received.replace(microsecond=0).isoformat().replace("+00:00", "Z"),
        "metadata_source": "email",
    }


def _subject_journal(subject: str, publisher: str) -> str:
    if publisher == "APA":
        match = re.match(r"APA PsycAlert\s*[-–—:]\s*(.+)$", subject, re.I)
        return match.group(1).strip() if match else ""
    if publisher == "Cambridge":
        match = re.match(r"New (?:Issue|Articles?|content) (?:of|for|in)\s+(.+?)\s+available on Cambridge Core$", subject, re.I)
        return match.group(1).strip() if match else ""
    if publisher == "Elsevier":
        return re.split(r"\s*:\s*(?:Alert|Volume)\b", subject, maxsplit=1, flags=re.IGNORECASE)[0].strip()
    if publisher == "SAGE":
        match = re.search(r"\bfor\s+(.+)$", subject, re.IGNORECASE)
        return match.group(1).strip() if match else ""
    if publisher == "Taylor & Francis":
        match = re.search(r"\bfor\s+(.+?)(?:\s+are now available|\s+New articles)\b", subject, re.IGNORECASE)
        return match.group(1).strip() if match else "Taylor & Francis"
    if publisher == "Wiley":
        match = re.search(r"(?:Alert|Articles Alert):\s*(.+)$", subject, re.IGNORECASE)
        return re.sub(r",\s*Vol(?:ume)?\..*$", "", match.group(1)).strip() if match else ""
    return "Nature" if publisher == "Nature" else ""


def _publisher(subject: str, sender: str, body: str) -> str:
    sender = sender.casefold()
    if sender == "oxfordacademicalerts@oup.com" and subject.casefold().startswith("new issue:"):
        return OXFORD
    subject_low = subject.casefold()
    if sender == "psycalerts@info.apa.org" and subject_low.startswith("apa psycalert"):
        return "APA"
    if sender.endswith(("@updates.cambridge.org", "@cambridge.org")) and re.match(
            r"new (?:issue|articles?|content) (?:of|for|in) .+ available on cambridge core$", subject_low):
        return "Cambridge"
    if "sciencedirect@notification.elsevier.com" in sender and ("alert" in subject_low or "volume" in subject_low):
        return "Elsevier"
    if sender.endswith("@sagepub.com") and ("onlinefirst" in subject_low or "online first" in subject_low):
        return "SAGE"
    if sender.endswith("@tandfonline.com") and "article" in subject_low:
        return "Taylor & Francis"
    if sender.endswith("@email.taylorandfrancis.com") and ("ready to read" in subject_low or "article" in subject_low):
        return "Taylor & Francis"
    if sender.endswith(("@wiley.com", "@email2.wiley.com")):
        if "alert" in subject_low or "new article" in subject_low or "early view" in subject_low:
            return "Wiley"
    if sender.endswith(("@nature.com", "@springernature.com", "@ealerts.nature.com")) and "alert" in subject_low:
        return "Nature"
    return ""


def _is_usable_anchor(url: str, title: str, publisher: str) -> bool:
    if not url.startswith(("https://", "http://")) or len(title) < 12:
        return False
    low = title.casefold()
    if URL_LIKE_TITLE.fullmatch(low) or BOILERPLATE.search(low) or low in {"read article", "read issue", "view latest articles", "editorial board", "elsevier b.v.", "browse table of contents", "issue information"} or low.startswith(("new articles in press", "http://", "https://")) or re.match(r"^(?:volume|issue)\s+\d", low) or any(term in low for term in ("safe senders", "forward to", "browse journals", "search all", "publish with", "view books", "add to your", "view these articles")):
        return False
    host = (urllib.parse.urlparse(url).hostname or "").casefold()
    domains = {
        "Elsevier": ("elsevier.com", "sciencedirect.com"),
        "SAGE": ("sagepub.com",),
        "Taylor & Francis": ("tandfonline.com", "taylorandfrancis.com"),
        "Wiley": ("wiley.com",),
        "Nature": ("nature.com", "springernature.com"),
        "APA": ("apa.org",),
        "Cambridge": ("cambridge.org",),
    }.get(publisher, ())
    return any(host == domain or host.endswith("." + domain) for domain in domains)


def _parse_wiley_alert(message: MailMessage, parser: WileyAlertParser, journal: str) -> list[dict[str, Any]]:
    articles = []
    header_end = min(start for start, _ in parser.items)
    issue = re.search(r"\bVolume\s+(\d+),\s*Issue\s+(\d+)",
                      clean_text("".join(parser.parts[:header_end])), re.I)
    for item_start, item_end in sorted(parser.items):
        titles = [anchor for anchor in parser.anchors
                  if item_start <= anchor[2] < anchor[3] <= item_end
                  and _is_usable_anchor(anchor[0], anchor[1], "Wiley")]
        if not titles:
            continue
        url, title, start, end = titles[0]
        block = "".join(parser.parts[end:item_end])
        author_block = next(("".join(parser.parts[a:b]) for a, b in parser.author_blocks
                             if end <= a < b <= item_end), "")
        authors = clean_text(author_block) if author_block else _block_metadata("Wiley", block)[0]
        article = _article(journal, "Wiley", title, url, authors, "", message.received_at)
        publication = re.search(r"(?:First Published|Version of Record online):\s*(.+)", clean_text(block), re.I)
        article["published"], article["publication_text"] = extract_publication_date(publication[1] if publication else "")
        if issue:
            article["volume"], article["issue"] = issue.groups()
        pages = re.search(r"\bPages:\s*(\d+)\s*[-–]\s*(\d+)", block, re.I)
        if pages:
            article["pages"] = "-".join(pages.groups())
        else:
            locator = re.search(r"\be\d{4,}\b", block)
            article["pages"] = locator[0] if locator else ""
        article["is_open_access"] = bool(
            any(OPEN_ACCESS_LABEL.fullmatch(clean_text(part)) for part in parser.parts[item_start:item_end])
            or any(item_start <= position < item_end for position in parser.open_access_positions)
        )
        articles.append(article)
    return articles


def _parse_nature_alert(message: MailMessage, parser: NatureAlertParser, journal: str) -> list[dict[str, Any]]:
    """Read article cards across sections, excluding roundups and promotions."""
    articles = []
    section = subsection = ""
    named_sections = any(not url and title for url, title, _, _ in parser.anchors)
    styled_cards = any(size == "18" for _, _, size in parser.spans)
    for index, (url, title, start, end) in enumerate(parser.anchors):
        if not url and title:
            section, subsection = title, ""
            continue
        # Also support templates whose section labels are ordinary block text.
        previous_end = parser.anchors[index - 1][3] if index else 0
        headings = re.findall(
            r"(?:^|\n)\s*(Work|Career|News|News in Focus|Research|Research Highlights|Comment|"
            r"Books(?: & Arts)?|Opinion|Editorial|World View|New Online|This week|"
            r"Amendments & Corrections|Spotlight|Collections)\s*(?=\n|$)",
            "".join(parser.parts[previous_end:start]), re.I,
        )
        if named_sections and headings and headings[-1].casefold() == "new online":
            # Nature uses a plain span instead of h3 for this subsection.
            subsection = "New Online"
        elif headings and not named_sections:
            section, subsection = headings[-1], ""
        # An h3 applies to subsequent cards until the next h3 or section.
        for a, b in parser.subheadings:
            if previous_end <= a < b <= start:
                subsection = clean_text("".join(parser.parts[a:b]))
        if (section.casefold() in {"spotlight", "collections"}
                or not _is_usable_anchor(url, title, "Nature")
                or re.fullmatch(r"This (?:issue|week)'s Research Highlights", title, re.I)):
            continue
        cells = [(a, b) for a, b in parser.cells if a <= start < end <= b]
        cell_end = min(cells, key=lambda cell: cell[1] - cell[0])[1] if cells else None
        structured_title = any(a <= start < end <= b and size == "18" for a, b, size in parser.spans)
        if cell_end is not None and structured_title:
            summaries = [clean_text("".join(parser.parts[a:b])) for a, b, size in sorted(parser.spans)
                         if end <= a < b <= cell_end and size in {"12", "16"}]
            bylines = [clean_text("".join(parser.parts[a:b])) for a, b, size in sorted(parser.spans)
                       if end <= a < b <= cell_end and size in {"10", "14"}]
            authors, snippet = ", ".join(filter(None, bylines)), " ".join(filter(None, summaries))
            block_end = cell_end
        elif styled_cards:
            continue
        else:
            # Older templates without styled article cards.
            block_end = parser.anchors[index + 1][2] if index + 1 < len(parser.anchors) else len(parser.parts)
            authors, snippet = _block_metadata("Nature", "".join(parser.parts[end:block_end]))
            if not authors and not snippet:
                continue
        authors_text = authors
        truncated = bool(re.search(r"\s+et al\.?$", authors))
        authors = re.sub(r"\s+et al\.?$", "", authors)
        article = _article(journal, "Nature", title, url, authors, snippet, message.received_at)
        # An incidental date in the summary is not a publication date.
        article["published"], article["publication_text"] = "", ""
        article["authors_text"] = authors_text
        article["section"] = section
        article["subsection"] = subsection
        article["authors_truncated"] = truncated
        article["is_open_access"] = _has_open_access_label("".join(parser.parts[end:block_end])) or any(
            end <= position < block_end for position in parser.open_access_positions)
        articles.append(article)
    return articles


def _parse_apa_alert(message: MailMessage, parser: AnchorParser, journal: str) -> list[dict[str, Any]]:
    articles = []
    for index, (url, title, start, end) in enumerate(parser.anchors):
        if not _is_usable_anchor(url, title, "APA") or normalize_title(title) == normalize_title(journal):
            continue
        next_start = parser.anchors[index + 1][2] if index + 1 < len(parser.anchors) else len(parser.parts)
        # A title must be followed by APA's author/date/issue row. This excludes
        # membership, advertisements, Read More and social/footer links.
        metadata = APA_METADATA.match(clean_text("".join(parser.parts[end:next_start])))
        if not metadata:
            continue
        try:
            published = datetime.strptime(metadata["date"], "%m/%d/%Y").date().isoformat()
        except ValueError:
            continue
        article = _article(journal, "APA", title, url, "", "", message.received_at)
        article["authors_text"] = metadata["authors"]
        article["authors"] = [name.strip() for name in metadata["authors"].split(";") if name.strip()]
        if metadata["authors"].casefold() == "no authorship indicated":
            article["authors"] = []
            article["authors_text"] = ""
        article.update(published=published, publication_text=metadata["date"],
                       volume=metadata["volume"], issue=metadata["issue"], is_open_access=False)
        articles.append(article)
    return articles


def _parse_cambridge_alert(message: MailMessage, parser: AnchorParser, journal: str) -> list[dict[str, Any]]:
    def citation(title: str) -> bool:
        return title.casefold().startswith(journal.casefold() + ",") and bool(re.search(r"\bVolume\s+\d+", title, re.I))

    candidates = [anchor for anchor in parser.anchors
                  if _is_usable_anchor(anchor[0], anchor[1], "Cambridge")
                  and normalize_title(anchor[1]) != normalize_title(journal) and not citation(anchor[1])]
    articles = []
    for index, (url, title, start, end) in enumerate(candidates):
        block_end = candidates[index + 1][2] if index + 1 < len(candidates) else len(parser.parts)
        block = "".join(parser.parts[end:block_end])
        doi_match = re.search(r"\bdoi\s*:\s*(10\.\d{4,9}/[-._;()/:A-Z0-9]+)", clean_text(block), re.I)
        if not doi_match or re.search(r"\b(?:cover and (?:front|back) matter|front matter|back matter)\b", title, re.I):
            continue
        citation_start = next((a[2] for a in parser.anchors if end <= a[2] < block_end and citation(a[1])), block_end)
        author_block = "".join(parser.parts[end:citation_start])
        authors, _ = _block_metadata("Cambridge", author_block)
        article = _article(journal, "Cambridge", title, url, authors, "", message.received_at, doi_match[1])
        publication = re.search(r"Published Online(?: on)?\s+(.+)$", clean_text(block), re.I)
        article["published"], article["publication_text"] = extract_publication_date(publication[1] if publication else "")
        volume_issue = re.search(r"\bVolume\s+(\d+)\s*/\s*Issue\s+(\d+)", block, re.I)
        if volume_issue:
            article["volume"], article["issue"] = volume_issue.groups()
        pages = re.search(r"\bpp\.?\s+([a-z]?\d+)\s*[-–]\s*([a-z]?\d+)", block, re.I)
        if pages:
            article["pages"] = "-".join(pages.groups())
        article["is_open_access"] = _has_open_access_label(block) or any(end <= p < block_end for p in parser.open_access_positions)
        articles.append(article)
    return articles


OXFORD = "Oxford University Press"
EDUCATION_SENDERS = {
    "newsletter@hechingerreport.org": "Hechinger",
    "newsletters@timeshighereducationnewsletters.com": "THE",
    "gemreport@gem-report.unesco.org": "UNESCO",
    "eei_pubs@rand.org": "RAND",
}


EMAIL_IN_LINK = re.compile(r"[a-z0-9.!#$%&'*+/=?^_`{|}~-]+@[a-z0-9-]+(?:\.[a-z0-9-]+)+", re.I)


def exposes_email(url: str) -> bool:
    """Inspect a copy locally, without following or rewriting campaign redirects."""
    pending = [url]
    for _ in range(3):
        nested = []
        for value in pending:
            for _ in range(3):
                decoded = urllib.parse.unquote(value)
                if decoded == value:
                    break
                value = decoded
            if EMAIL_IN_LINK.search(value):
                return True
            tokens = set(re.findall(r"[A-Za-z0-9_+-]{8,}", value))
            # Standard Base64 query values can also contain slashes.
            tokens.update(re.findall(r"[?&=]([A-Za-z0-9+/]{8,})", value))
            for token in tokens:
                try:
                    raw = base64.urlsafe_b64decode(token + "=" * (-len(token) % 4))
                    nested.append(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    pass
            for token in re.findall(r"[A-Za-z2-7]{8,}", value):
                try:
                    raw = base64.b32decode(token + "=" * (-len(token) % 8), casefold=True)
                    nested.append(raw.decode("utf-8", errors="replace"))
                except ValueError:
                    pass
        pending = nested
    return False


def public_link(url, domain, title):
    url = url.strip()
    parsed = urllib.parse.urlsplit(url)
    if parsed.scheme in {"http", "https"} and parsed.hostname and not exposes_email(url):
        return url, False
    query = urllib.parse.urlencode({"q": f"site:{domain} {title}"})
    return f"https://www.google.com/search?{query}", True


def oxford_articles(message, parser):
    match = re.match(r"New issue:\s*(.+?),\s*Volume\s+([^,]+),\s*Issue\s+([^,]+)", message.subject, re.I)
    if not match:
        return []
    journal, volume, issue = match.groups()
    articles = []
    for i, (url, title, start, end) in enumerate(parser.anchors):
        if not title or title == journal or re.match(
                r"^(view |manage |subscribe|unsubscribe|privacy|contact |sign |update |more alerts|oxford academic|terms |email alerts|read more)", title, re.I):
            continue
        host = urllib.parse.urlsplit(url).hostname
        if host == "click.skem1.com":
            if re.search(r"copyright ©|you are receiving this|manage your alerts|unsubscribe",
                         "".join(parser.parts[:start]), re.I):
                break
            if not articles and not re.search(r"\b(?:articles|editorial|reviews|forum|research papers)\b",
                                              "".join(parser.parts[:start]), re.I):
                continue
        elif host != "academic.oup.com" or "/article" not in url:
            continue
        stop = parser.anchors[i+1][2] if i+1 < len(parser.anchors) else len(parser.parts)
        lines = [clean_text(x) for x in "".join(parser.parts[end:stop]).splitlines() if clean_text(x)]
        authors = next((x for x in lines if not OPEN_ACCESS_LABEL.fullmatch(x)), "")
        if re.match(r"^(?:copyright|©|articles$|book reviews$|forum$|you (?:are|have)|this email)", authors, re.I):
            authors = ""
        link, search = public_link(url, "academic.oup.com", title)
        article = _article(journal, OXFORD, title, link, authors, "", message.received_at)
        article.update(volume=volume, issue=issue, search_link=search,
                       is_open_access=any(OPEN_ACCESS_LABEL.fullmatch(x) for x in lines)
                       or any(start <= p < stop for p in parser.open_access_positions))
        articles.append(article)
    return articles


def proof_points_entries(message, parser, body):
    """Pair the column button with its heading and collect only Lit review citations."""
    if not re.search(r"\bProof\s+Points\b", body, re.I):
        return
    if not message.html_body:
        column = re.search(r"Read the column\s+(https?://\S+)", body, re.I)
        if column:
            yield message.subject, column[1], "Proof Points"
        review = re.search(r"(?im)^\*+Lit review\*+\s*$", body)
        if review:
            citations = re.split(r"(?im)^\**(?:Become a sponsor|Donate|Is this edition|Unsubscribe)", body[review.end():], maxsplit=1)[0]
            for title, url in re.findall(r"\*\*([^*\r\n]+)\*\*\s+(https?://\S+)", citations):
                yield title, url, "Lit review"
        return

    # Some editions put an empty, hidden h2 immediately after Lit review.
    headings = [(start, clean_text("".join(parser.parts[start:end])))
                for start, end in parser.heading_ranges]
    headings = [(start, label) for start, label in headings if label]
    for i, (start, heading) in enumerate(headings):
        stop = headings[i + 1][0] if i + 1 < len(headings) else len(parser.parts)
        for url, label, pos, _ in parser.anchors:
            if not (start <= pos < stop and url and label):
                continue
            if heading.casefold() == "lit review":
                if re.match(r"become a sponsor|donate|share your thoughts|subscribe|unsubscribe|manage |click here|newsletters", label, re.I):
                    break
                yield label, url, "Lit review"
            elif label.casefold() == "read the column":
                yield heading, url, "Proof Points"
                break


def the_section_entries(parser):
    """THE uses h1/h2 for news and h3/h4 for practical insights."""
    sections = ("In focus", "Opinion", "Global higher education news",
                "Practical insights for academics and university staff")
    active = ""
    level = 0
    for i, (start, end) in enumerate(parser.heading_ranges):
        heading = clean_text("".join(parser.parts[start:end]))
        current = parser.heading_levels[start]
        label, _, inline_title = heading.replace("：", ":").partition(":")
        section = next((name for name in sections if name.casefold() == label.strip().casefold()), "")
        if section:
            active, level = section, current
            title = inline_title.strip()
        elif current <= level:
            active = ""
            continue
        else:
            title = heading
        if not active or not title:
            continue
        stop = parser.heading_ranges[i + 1][0] if i + 1 < len(parser.heading_ranges) else len(parser.parts)
        # The story link often wraps a phrase in the paragraph below the headline.
        url = next((u for u, text, pos, _ in parser.anchors
                    if start <= pos < stop and text and re.match(r"https?://", u, re.I)
                    and not re.fullmatch(r"Latest news|Learn more|Privacy policy|Unsubscribe|here", text, re.I)), "")
        if url:
            yield title, url, active
        if section and inline_title:
            # A lower-level sponsored heading follows the standalone focus article.
            active = ""


def education_items(message, source):
    parser = AnchorParser()
    parser.feed(message.html_body)
    parser.close()
    body = "".join(parser.parts) or message.text_body
    items = {}

    def add(title, url, domain, section=""):
        title = clean_text(title)
        if len(title) < 8:
            return
        link, search = public_link(url, domain, title)
        key = urllib.parse.urlsplit(link).path if source == "RAND" and not search else title.casefold()
        entry = dict(source=source, title=title, url=link, search_link=search)
        if section:
            entry["section"] = section
        items.setdefault(key, entry)

    if source == "Hechinger":
        for title, url, section in proof_points_entries(message, parser, body):
            add(title, url, "hechingerreport.org", section)
    elif source == "THE":
        section = re.search(r"today[’']s\s+essential\s+reads", body, re.I)
        if section:
            offsets = [0]
            for part in parser.parts:
                offsets.append(offsets[-1] + len(part))
            end = next((p for p in parser.headings if offsets[p] >= section.end()), len(parser.parts))
            block = "".join(parser.parts[:end])[section.end():] if message.html_body else body[section.end():]
            block = re.split(r"(?im)^\s*(?:In focus:|Opinion\b|Sponsored content|Global higher education news|Practical insights for academics|Copyright)", block)[0]
            markers = list(re.finditer(r"(?m)^\s*\d{1,2}[.)]\s*", block))
            base = section.end()
            ranges = [(base + marker.end(), base + (markers[i+1].start() if i+1 < len(markers) else len(block)))
                      for i, marker in enumerate(markers)]
            if not ranges:
                ranges = [(offsets[left], offsets[right]) for left, right in parser.list_items
                          if base <= offsets[left] < base + len(block)]
            for left, right in ranges:
                url = next((u for u, label, pos, _ in parser.anchors if label and left <= offsets[pos] < right), "")
                sentence = re.sub(r"https?://\S+", "", body[left:right])
                add(sentence, url, "timeshighereducation.com", "Today’s essential reads")
        for title, url, name in the_section_entries(parser):
            add(title, url, "timeshighereducation.com", name)
    elif source == "RAND":
        for url, title, _, _ in parser.anchors:
            if re.match(r"^/(pubs|commentary|blog|research)/", urllib.parse.urlsplit(url).path) and not re.match(
                    r"^(free download|download|read more|view report|https?:)", title, re.I):
                add(title, url, "rand.org")
    elif source == "World Bank":
        if re.search(r"welcome|confirm|subscription", message.subject, re.I):
            return []
        for url, title, _, _ in parser.anchors:
            parsed = urllib.parse.urlsplit(url)
            if parsed.hostname not in {"www.worldbank.org", "worldbank.org", "openknowledge.worldbank.org", "blogs.worldbank.org"}:
                continue
            if re.search(r"education|learning|schools?|teachers?|students?", title, re.I):
                add(title, url, parsed.hostname)
    elif source == "UNESCO":
        for i, (start, stop) in enumerate(parser.heading_ranges):
            title = clean_text("".join(parser.parts[start:stop]))
            if re.match(r"^(subscribe|follow|connect|global education monitoring report$|contact)", title, re.I):
                continue
            end = parser.heading_ranges[i+1][0] if i+1 < len(parser.heading_ranges) else len(parser.parts)
            links = [(url, label) for url, label, pos, _ in parser.anchors if start <= pos < end and label
                     and not re.match(r"^(sign up|unsubscribe|facebook|twitter|linkedin|instagram|youtube)", label, re.I)]
            if links:
                url = next((u for u, label in links if re.match(r"read|download", label, re.I)), links[0][0])
                add(title, url, "unesco.org")
                for u, label in links:
                    if u != url and re.match(r"Read the .*(chapter|edition|report)", label, re.I):
                        add(label, u, "unesco.org")
    return list(items.values())


def parse_message(message: MailMessage) -> tuple[list[dict[str, Any]], str]:
    body = message.html_body or message.text_body
    publisher = _publisher(message.subject, message.sender, body)
    if not publisher:
        return [], "unrecognized"
    journal = _subject_journal(message.subject, publisher)
    parser = (WileyAlertParser() if publisher == "Wiley" else
              NatureAlertParser() if publisher == "Nature" else AnchorParser())
    if message.html_body:
        try:
            parser.feed(message.html_body)
            parser.close()
        except Exception:
            parser.anchors = []
    articles: list[dict[str, Any]] = []
    if not journal and publisher == "Wiley":
        visible = [clean_text(line) for line in "".join(parser.parts).splitlines() if clean_text(line)]
        for index, line in enumerate(visible):
            if index and (line == "Early View" or re.match(r"Volume \d", line)):
                journal = visible[index - 1]
                break
    if publisher == OXFORD:
        articles = oxford_articles(message, parser)
    elif publisher == "APA":
        articles = _parse_apa_alert(message, parser, journal)
    elif publisher == "Cambridge":
        articles = _parse_cambridge_alert(message, parser, journal)
    elif publisher == "Wiley" and parser.items:
        articles = _parse_wiley_alert(message, parser, journal)
    elif publisher == "Nature":
        articles = _parse_nature_alert(message, parser, journal)
    dedicated = publisher in {OXFORD, "APA", "Cambridge", "Nature"} or (publisher == "Wiley" and parser.items)
    for index, (url, title, start, end) in enumerate([] if dedicated else parser.anchors):
        if not _is_usable_anchor(url, title, publisher) or normalize_title(title) == normalize_title(journal):
            continue
        next_start = parser.anchors[index + 1][2] if index + 1 < len(parser.anchors) else len(parser.parts)
        next_prelude = _open_access_prelude_start(parser.parts, end, next_start, parser.open_access_positions)
        block_end = next_prelude if next_prelude is not None else next_start
        block = "".join(parser.parts[end:block_end])
        previous_end = parser.anchors[index - 1][3] if index else 0
        preceding_start = _open_access_prelude_start(parser.parts, previous_end, start, parser.open_access_positions)
        preceding_label = preceding_start is not None
        authors, snippet = _block_metadata(publisher, block)
        article = _article(journal, publisher, title, url, authors, snippet, message.received_at)
        article["published"], article["publication_text"] = extract_publication_date(block)
        article["is_open_access"] = bool(
            _has_open_access_label(block)
            or any(end <= position < block_end for position in parser.open_access_positions)
            or preceding_label
        )
        articles.append(article)
    if publisher == "SAGE":
        plain = message.text_body or (message.html_body if not re.search(r"<[^>]+>", message.html_body) else "".join(parser.parts))
        lines = [clean_text(line) for line in plain.splitlines() if clean_text(line)]
        for index, line in enumerate(lines):
            if not SAGE_TYPE_LABEL.fullmatch(line):
                continue
            block = []
            is_open_access = False
            for following in lines[index + 1:]:
                if following.startswith(("https://", "http://")):
                    if len(block) >= 2:
                        date = block.pop() if re.search(r"OnlineFirst|Online First", block[-1], re.I) else ""
                        authors = block.pop()
                        title = " ".join(block)
                        if _is_usable_anchor(following, title, publisher):
                            article = _article(journal, publisher, title, following, authors, "", message.received_at)
                            article["published"], article["publication_text"] = extract_publication_date(date)
                            article["is_open_access"] = is_open_access
                            articles.append(article)
                    break
                if SAGE_TYPE_LABEL.fullmatch(following) or following.startswith("---"):
                    break
                if OPEN_ACCESS_LABEL.fullmatch(following):
                    is_open_access = True
                    continue
                block.append(following)
    unique: list[dict[str, Any]] = []
    seen: dict[str, dict[str, Any]] = {}
    for article in articles:
        key = normalize_doi(article["doi"]) or normalize_title(article["title"])
        if not key:
            continue
        if key in seen:
            # MIME alternatives can supply metadata missing from the HTML link.
            previous = seen[key]
            for field in ("authors_text", "authors", "published", "publication_text"):
                if not previous.get(field) and article.get(field):
                    previous[field] = article[field]
            previous["is_open_access"] = bool(previous.get("is_open_access") or article.get("is_open_access"))
            continue
        if publisher != OXFORD and exposes_email(article["url"]):
            doi = article.get("doi")
            article["url"] = (f"https://doi.org/{doi}" if doi else
                              "https://www.google.com/search?" + urllib.parse.urlencode({"q": article["title"]}))
            article["guid"] = doi or article["url"]
            article["search_link"] = not doi
        seen[key] = article
        unique.append(article)
    return unique, ("ok" if unique else "no_articles")


def clean_legacy_email_articles(articles: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
    """Remove definite navigation records produced by the old anchor parser."""
    result = []
    for original in articles:
        article = dict(original)
        if str(article.get("metadata_source", "")).startswith("email"):
            title = clean_text(article.get("title", ""))
            if (normalize_title(title) == normalize_title(article.get("journal", ""))
                    or not _is_usable_anchor(article.get("url", ""), title, article.get("publisher", ""))):
                continue
            abstract = article.get("abstract", "")
            if article.get("abstract_source") == "email" and (
                    re.fullmatch(r"(?:Research|Review|Original|Full) Article|Comment|Open Access", abstract, re.I)
                    or re.search(r"@media|\.responsive[-{]|\.mobile[-{]", abstract)):
                article["abstract"] = ""
                article["abstract_source"] = ""
        result.append(article)
    return result


def parse_messages(messages: Iterable[MailMessage]) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    articles: list[dict[str, Any]] = []
    stats = {"messages": 0, "recognized": 0, "unrecognized": 0, "empty": 0, "errors": 0, "parsers": {}, "failed_messages": [], "empty_messages": []}
    for message in messages:
        stats["messages"] += 1
        try:
            source = EDUCATION_SENDERS.get(message.sender.casefold())
            if re.fullmatch(r"[^@]+@(?:[a-z0-9-]+\.)*worldbank\.org", message.sender, re.I):
                source = "World Bank"
            if source:
                entries = education_items(message, source)
                stats.setdefault("education", []).extend(entries)
                stats["education_messages"] = stats.get("education_messages", 0) + 1
                continue
            current, result = parse_message(message)
        except Exception as error:
            stats["errors"] += 1
            stats["failed_messages"].append({
                "subject": " ".join(message.subject.split()) or "（无主题）",
                "reason": type(error).__name__,
            })
            continue
        if result == "unrecognized":
            stats["unrecognized"] += 1
        elif result == "no_articles":
            stats["empty"] += 1
            stats["empty_messages"].append({"subject": " ".join(message.subject.split()) or "（无主题）"})
        else:
            stats["recognized"] += 1
            publisher = current[0]["publisher"] if current else "unknown"
            stats["parsers"].setdefault(publisher, 0)
            stats["parsers"][publisher] += len(current)
        articles.extend(current)
    return articles, stats
