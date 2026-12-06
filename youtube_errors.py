"""Shared, safe YouTube failure categories for the importer and connection check."""

import re


MESSAGES = {
    "missing_cookie": "No YouTube cookie is saved. Import a fresh cookies.txt file, then verify again.",
    "invalid_cookie": "The saved cookie file could not be loaded. Import a fresh Netscape cookies.txt file.",
    "cookie_expired": "YouTube rejected the saved session. Sign in to YouTube and export fresh cookies.",
    "sign_in_or_bot_challenge": "YouTube asked for sign-in or a bot check. Verify the saved connection in Settings. If a fresh export still fails, the server network may be restricted.",
    "rate_limited": "YouTube is rate-limiting this server. Wait before trying again.",
    "forbidden": "YouTube refused the request (403). Verify the connection and try another video to check whether access is restricted.",
    "unavailable": "The source reports this video is unavailable. Check the original link.",
    "private": "This video is private. Only accounts with access can view it.",
    "members_only": "This video requires a membership with access to the source.",
    "age_restricted": "This video is age-restricted. Use cookies from a YouTube account that can view the video.",
    "geo_restricted": "This video is not available in the server's region.",
    "copyright": "This video is blocked due to copyright restrictions.",
    "runtime_missing": "The server could not run the JavaScript solver required by YouTube.",
    "timeout": "The request to YouTube timed out. Try again later.",
    "network_error": "The server could not connect to YouTube. Retry when the connection is available.",
    "no_media": "YouTube did not provide a supported downloadable format for this video.",
    "invalid_media": "The media server returned an empty response or an error page instead of media.",
    "storage_unavailable": "Saved account credentials could not be read. Retry after account storage recovers.",
    "ffmpeg": "The server could not process the media with FFmpeg.",
    "unsupported_url": "This URL is not supported. Check the original video link.",
    "extractor_error": "YouTube extraction failed. Verify the connection in Settings and retry.",
}


def failure_category(message: str, *, session_failure: str | None = None) -> str:
    value = message.lower()
    if re.search(r"\b429\b", value) or any(term in value for term in ("too many requests", "rate limit")):
        return "rate_limited"
    restrictions = (
        (("copyright",), "copyright"),
        (("geo-restrict", "geo restrict", "geo-block", "geoblock", "not available in your country",
          "not available in your region", "not available from your location", "made this video available in your country"), "geo_restricted"),
        (("private video", "video is private", "private content"), "private"),
        (("members-only", "channel's members", "members only"), "members_only"),
        (("age-restrict", "age restrict", "age verif", "age gate", "confirm your age", "verify your age"), "age_restricted"),
    )
    for phrases, category in restrictions:
        if any(phrase in value for phrase in phrases):
            return category

    if any(term in value for term in ("failed to load cookies", "cookies file must be netscape",
                                    "does not look like a netscape", "invalid netscape")):
        return "invalid_cookie"
    if any(term in value for term in ("cookies are no longer valid", "cookies have expired", "cookie has expired")):
        return "cookie_expired"
    if session_failure in ("invalid_cookie", "cookie_expired"):
        return session_failure
    if re.search(r"\b403\b", value) or "forbidden" in value:
        return "forbidden"

    categories = (
        (("no supported javascript", "challenge solver", "js runtime", "solving failed"), "runtime_missing"),
        (("sign in", "not a bot", "bot detection", "authentication required", "unauthorized", "http error 401"), "sign_in_or_bot_challenge"),
        (("requested format", "no matching format", "no video formats", "sabr", "missing a url"), "no_media"),
        (("ffmpeg", "ffprobe"), "ffmpeg"),
        (("unsupported url",), "unsupported_url"),
        (("timed out", "timeout"), "timeout"),
        (("connection", "name resolution", "certificate", "network is unreachable", "bad gateway",
          "internal server error", "service unavailable", "http error 5"), "network_error"),
        (("video unavailable", "video is unavailable", "not available", "removed", "deleted"), "unavailable"),
    )
    for phrases, category in categories:
        if any(phrase in value for phrase in phrases):
            return category
    return "extractor_error"


class QuietYoutubeLogger:
    """Keep only session failure categories. yt-dlp messages can contain credentials or signed URLs."""

    session_failure = None

    def debug(self, message):
        pass

    def warning(self, message):
        category = failure_category(message)
        if category in ("invalid_cookie", "cookie_expired"):
            self.session_failure = category

    error = warning
