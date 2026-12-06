"""Normalize credentials before saving them for a platform."""

import re
import time


MAX_COOKIE_BYTES = 1024 * 1024
PLATFORM_DOMAINS = {
    "bilibili": "bilibili.com",
    "youtube": "youtube.com",
    "douyin": "douyin.com",
    "kuaishou": "kuaishou.com",
}
YOUTUBE_RELATED_DOMAINS = ("youtu.be", "google.com", "google.com.hk", "youtube-nocookie.com")
YOUTUBE_LOGIN_NAMES = {
    "SID", "SSID", "HSID", "APISID", "SAPISID", "LOGIN_INFO",
    "__Secure-1PSID", "__Secure-3PSID", "__Secure-1PAPISID", "__Secure-3PAPISID",
}
COOKIE_NAME = re.compile(r"[!#$%&'*+\-.^_`|~0-9A-Za-z]+")
HTTP_ONLY = "#HttpOnly_"
NETSCAPE_HEADER = "# Netscape HTTP Cookie File"


def _is_domain_or_subdomain(host: str, domain: str) -> bool:
    return host == domain or host.endswith("." + domain)


def cookie_matches_platform(platform: str, cookie_domain: str) -> bool:
    domain = PLATFORM_DOMAINS[platform]
    allowed = (domain, *YOUTUBE_RELATED_DOMAINS) if platform == "youtube" else (domain,)
    host = cookie_domain.removeprefix(HTTP_ONLY).removeprefix(".").lower()
    return any(_is_domain_or_subdomain(host, candidate) for candidate in allowed)


def _netscape_rows(text: str):
    for line in text.splitlines():
        if not line.strip() or (line.startswith("#") and not line.startswith(HTTP_ONLY)):
            continue
        yield line.split("\t")


def _header_rows(text: str, domain: str):
    for pair in text.removeprefix("Cookie:").split(";"):
        if not pair.strip():
            continue
        name, separator, value = pair.strip().partition("=")
        if not separator:
            raise ValueError("Paste cookie name=value pairs or import a Netscape cookies.txt file.")
        yield ["." + domain, "TRUE", "/", "TRUE", "0", name.strip(), value.strip()]


def normalize_cookie_import(
    platform: str, text: str, *, allow_header: bool = False, require_login: bool = True,
) -> tuple[str, int]:
    domain = PLATFORM_DOMAINS.get(platform)
    if not domain:
        raise ValueError("Unknown cookie platform.")
    if len(text.encode("utf-8")) > MAX_COOKIE_BYTES:
        raise ValueError("Cookie input must be 1 MiB or smaller.")
    text = text.removeprefix("\ufeff")
    if not text.strip():
        raise ValueError("Cookie input is empty.")
    if allow_header and "\n" not in text.strip() and "\r" not in text.strip() and "\t" not in text:
        rows = _header_rows(text.strip(), domain)
    else:
        rows = _netscape_rows(text)
    kept = []
    login_expiries = []
    for fields in rows:
        raw_host = fields[0]
        host = raw_host.removeprefix(HTTP_ONLY).removeprefix(".").lower()
        if not cookie_matches_platform(platform, raw_host):
            continue
        if len(fields) != 7:
            raise ValueError("Invalid cookie row. Export a fresh Netscape cookies.txt file.")
        _, subdomains, path, secure, expires, name, value = fields
        subdomains, secure = subdomains.upper(), secure.upper()
        if (not re.fullmatch(r"[a-z0-9-]+(?:\.[a-z0-9-]+)+", host)
                or subdomains not in ("TRUE", "FALSE")
                or secure not in ("TRUE", "FALSE")
                or not path.startswith("/")
                or not re.fullmatch(r"(?:[0-9]{1,12}(?:\.[0-9]{1,9})?)?", expires)
                or not COOKIE_NAME.fullmatch(name)
                or any(ord(char) < 32 or ord(char) == 127 for char in path + value)):
            raise ValueError("Invalid cookie row. Export a fresh Netscape cookies.txt file.")
        expiry = int(float(expires or "0"))
        if _is_domain_or_subdomain(host, domain) and name in YOUTUBE_LOGIN_NAMES and value:
            login_expiries.append(expiry)
        prefix = HTTP_ONLY if raw_host.startswith(HTTP_ONLY) else ""
        cookie_domain = ("." if subdomains == "TRUE" else "") + host
        kept.append("\t".join((prefix + cookie_domain, subdomains, path, secure, str(expiry), name, value)))
    if not kept:
        raise ValueError(f"No supported {platform} cookies found. Export cookies from the correct website.")
    if platform == "youtube" and require_login:
        if not login_expiries:
            raise ValueError("YouTube login cookies are missing. Export cookies.txt from a browser signed in to YouTube.")
        now = time.time()
        if all(expiry and expiry <= now for expiry in login_expiries):
            raise ValueError("The YouTube login cookies in this export have expired. Sign in and export them again.")
    return "\n".join([NETSCAPE_HEADER, "", *kept, ""]), len(kept)
