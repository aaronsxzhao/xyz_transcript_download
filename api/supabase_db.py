"""
Supabase database operations.
Provides user-scoped CRUD operations for podcasts, episodes, transcripts, and summaries.
"""

import json
import re
from typing import List, Optional, Dict, Any
from dataclasses import dataclass, asdict
from datetime import datetime, timezone

from config import USE_SUPABASE
from api.supabase_client import get_supabase_admin_client


# REAL rendered as JSON can round across a second boundary. Widen before
# serialization so reloading a transcript preserves its timed source IDs.
_SEGMENT_FIELDS = "start_time::float8,end_time::float8,text"


@dataclass
class PodcastRecord:
    id: int
    user_id: str
    pid: str
    title: str
    author: str
    description: str
    cover_url: str
    last_checked: Optional[str] = None
    created_at: Optional[str] = None
    platform: str = "xiaoyuzhou"
    feed_url: str = ""


@dataclass
class EpisodeRecord:
    id: int
    podcast_id: int
    user_id: str
    eid: str
    pid: str
    title: str
    description: str
    duration: int
    pub_date: str
    audio_url: str
    status: str
    error_message: str = ""
    created_at: Optional[str] = None
    updated_at: Optional[str] = None
    source_status: str = "unknown"


@dataclass
class TranscriptRecord:
    id: int
    user_id: str
    episode_id: str
    language: str
    duration: float
    text: str
    segments: List[Dict[str, Any]]
    created_at: Optional[str] = None


@dataclass
class SummaryRecord:
    id: int
    user_id: str
    episode_id: str
    title: str
    overview: str
    topics: List[str]
    takeaways: List[str]
    key_points: List[Dict[str, Any]]
    created_at: Optional[str] = None


class SupabaseDatabase:
    """Database operations using Supabase."""
    
    def __init__(self):
        self.client = get_supabase_admin_client()

    def get_saved_media_task_ids(self) -> set[str]:
        """Global cleanup inventory. Return identifiers only, without note data."""
        if not self.client:
            raise RuntimeError('Cannot verify saved media ownership')
        ids = set()
        offset = 0
        while True:
            rows = self.client.table('video_tasks').select('id').order('id').range(offset, offset + 999).execute().data or []
            ids.update(row['id'] for row in rows)
            if len(rows) < 1000:
                return ids
            offset += len(rows)

    def get_episode_annotations(self, user_id: str, episode_ids: List[str]) -> dict:
        if not self.client or not episode_ids:
            return {}
        from concurrent.futures import ThreadPoolExecutor
        def transcripts():
            return self.client.table("transcripts").select("episode_id").eq("user_id", user_id).in_("episode_id", episode_ids).execute().data or []
        def summaries():
            return self.client.table("summaries").select("episode_id,topics,summary_key_points(count)").eq("user_id", user_id).in_("episode_id", episode_ids).execute().data or []
        with ThreadPoolExecutor(max_workers=2) as pool:
            transcript_job, summary_job = pool.submit(transcripts), pool.submit(summaries)
            transcript_ids = {row["episode_id"] for row in transcript_job.result()}
            summary_rows = {row["episode_id"]: row for row in summary_job.result()}
        result = {}
        for eid in episode_ids:
            summary = summary_rows.get(eid)
            counts = (summary or {}).get("summary_key_points") or []
            result[eid] = {"has_transcript": eid in transcript_ids, "has_summary": summary is not None,
                           "topics_count": len((summary or {}).get("topics") or []),
                           "key_points_count": counts[0].get("count", 0) if counts else 0}
        return result

    def get_summary_podcast_metadata(self, user_id: str, episode_ids: List[str]) -> dict:
        if not self.client or not episode_ids:
            return {}
        metadata = {}
        for offset in range(0, len(episode_ids), 100):
            rows = (self.client.table("episodes").select("eid, podcasts(title, cover_url)")
                    .eq("user_id", user_id).eq("podcasts.user_id", user_id)
                    .in_("eid", episode_ids[offset:offset + 100]).execute().data or [])
            for row in rows:
                podcast = row.get("podcasts") or {}
                metadata[row["eid"]] = (podcast.get("title", ""), podcast.get("cover_url", ""))
        return metadata

    def get_subscription_user_ids(self) -> list[str]:
        """Enumerate subscription owners for the server's scheduled update job."""
        if not self.client:
            return []
        owners = set()
        offset = 0
        while True:
            rows = self.client.table("podcasts").select("user_id").order("id").range(offset, offset + 999).execute().data or []
            owners.update(row["user_id"] for row in rows if row.get("user_id"))
            if len(rows) < 1000:
                return sorted(owners)
            offset += 1000
    
    # ==================== Podcasts ====================
    
    def _row_to_podcast(self, row: dict) -> PodcastRecord:
        """Convert a DB row to PodcastRecord, handling missing columns gracefully."""
        return PodcastRecord(
            id=row["id"],
            user_id=row["user_id"],
            pid=row["pid"],
            title=row.get("title", ""),
            author=row.get("author", ""),
            description=row.get("description", ""),
            cover_url=row.get("cover_url", ""),
            last_checked=row.get("last_checked"),
            created_at=row.get("created_at"),
            platform=row.get("platform", "xiaoyuzhou"),
            feed_url=row.get("feed_url", ""),
        )

    def get_all_podcasts(self, user_id: str) -> List[PodcastRecord]:
        """Get all podcasts for a user."""
        if not self.client:
            return []
        
        result = self.client.table("podcasts").select("*").eq("user_id", user_id).execute()
        return [self._row_to_podcast(row) for row in result.data]
    
    def get_podcast(self, user_id: str, pid: str) -> Optional[PodcastRecord]:
        """Get a podcast by pid for a user."""
        if not self.client:
            return None
        
        result = self.client.table("podcasts").select("*").eq("user_id", user_id).eq("pid", pid).execute()
        if result.data:
            return self._row_to_podcast(result.data[0])
        return None
    
    def get_podcast_by_id(self, user_id: str, podcast_id: int) -> Optional[PodcastRecord]:
        """Get a podcast by database ID, filtered by user_id for security."""
        if not self.client:
            return None
        
        result = self.client.table("podcasts").select("*").eq("user_id", user_id).eq("id", podcast_id).execute()
        if result.data:
            return self._row_to_podcast(result.data[0])
        return None
    
    def add_podcast(self, user_id: str, pid: str, title: str, author: str = "",
                    description: str = "", cover_url: str = "",
                    platform: str = "xiaoyuzhou", feed_url: str = "") -> Optional[int]:
        """Add a new podcast for a user."""
        if not self.client:
            return None
        
        base = {
            "user_id": user_id,
            "pid": pid,
            "title": title,
            "author": author,
            "description": description,
            "cover_url": cover_url,
        }
        # Older Supabase projects may lack platform / feed_url; PostgREST returns PGRST204.
        attempts = [
            {**base, "platform": platform, "feed_url": feed_url},
            {**base, "platform": platform},
            base,
        ]
        last_err: Optional[Exception] = None
        for payload in attempts:
            try:
                result = self.client.table("podcasts").insert(payload).execute()
                if result.data:
                    return result.data[0]["id"]
            except Exception as e:
                last_err = e
                msg = str(e).lower()
                if "feed_url" in msg or "platform" in msg or "pgrst204" in msg or "schema cache" in msg:
                    continue
                raise
        if last_err:
            from logger import get_logger
            get_logger("api.supabase_db").error(
                "podcasts insert failed after compatibility retries: %s", last_err
            )
        return None
    
    def delete_podcast(self, user_id: str, pid: str) -> bool:
        """Delete a podcast and all its episodes."""
        if not self.client:
            return False
        
        self.client.table("podcasts").delete().eq("user_id", user_id).eq("pid", pid).execute()
        return True
    
    def update_podcast_cover(self, user_id: str, pid: str, cover_url: str) -> bool:
        """Update the cover URL for a podcast."""
        if not self.client:
            return False
        
        self.client.table("podcasts").update({
            "cover_url": cover_url
        }).eq("user_id", user_id).eq("pid", pid).execute()
        return True
    
    def update_podcast_checked(self, user_id: str, pid: str) -> bool:
        """Update the last checked timestamp for a podcast."""
        if not self.client:
            return False
        
        from datetime import datetime
        self.client.table("podcasts").update({
            "last_checked": datetime.now().isoformat()
        }).eq("user_id", user_id).eq("pid", pid).execute()
        return True
    
    # ==================== Episodes ====================
    
    def get_episodes_by_podcast(self, user_id: str, pid: str, offset: int = 0, limit: Optional[int] = None) -> List[EpisodeRecord]:
        """Get all episodes for a podcast."""
        if not self.client or not user_id:
            return []
        
        records = []
        while True:
            size = min(limit - len(records), 1000) if limit is not None else 1000
            result = (self.client.table("episodes").select("*").eq("user_id", user_id).eq("pid", pid)
                      .order("pub_date", desc=True).order("id", desc=True).range(offset, offset + size - 1).execute())
            rows = result.data or []
            records.extend(EpisodeRecord(**row) for row in rows)
            if len(rows) < size or (limit is not None and len(records) >= limit):
                return records
            offset += len(rows)
    
    def get_episode(self, user_id: str, eid: str) -> Optional[EpisodeRecord]:
        """Get an episode by eid."""
        if not self.client:
            return None
        
        result = self.client.table("episodes").select("*").eq("user_id", user_id).eq("eid", eid).execute()
        if result.data:
            return EpisodeRecord(**result.data[0])
        return None
    
    def episode_exists(self, user_id: str, eid: str) -> bool:
        """Check if an episode exists in the database."""
        if not self.client:
            return False
        
        result = self.client.table("episodes").select("eid").eq("user_id", user_id).eq("eid", eid).limit(1).execute()
        return len(result.data) > 0
    
    def add_episode(self, user_id: str, podcast_id: int, eid: str, pid: str, title: str,
                    description: str = "", duration: int = 0, pub_date: str = "",
                    audio_url: str = "", status: str = "pending") -> Optional[int]:
        """Add a new episode."""
        if not self.client:
            return None
        
        result = self.client.table("episodes").insert({
            "user_id": user_id,
            "podcast_id": podcast_id,
            "eid": eid,
            "pid": pid,
            "title": title,
            "description": description,
            "duration": duration,
            "pub_date": pub_date,
            "audio_url": audio_url,
            "status": status
        }).execute()
        
        if result.data:
            return result.data[0]["id"]
        return None
    
    def saved_feed_ids(self, user_id: str, eids: list[str]) -> set[str]:
        if not self.client or not user_id:
            raise RuntimeError("Episode storage unavailable")
        known = set()
        for start in range(0, len(eids), 64):
            existing = (self.client.table("episodes").select("eid").eq("user_id", user_id)
                        .in_("eid", eids[start:start + 64]).execute().data)
            known.update(row["eid"] for row in existing)
        return known

    def insert_feed_rows(self, user_id: str, rows: list[dict], *, prechecked: bool) -> set[str]:
        """Skip unchanged rows on polling. The unique constraint arbitrates concurrent imports."""
        if not self.client or not user_id:
            raise RuntimeError("Episode storage unavailable")
        inserted = set()
        for start in range(0, len(rows), 64):
            page = rows[start:start + 64]
            if not prechecked:
                known = self.saved_feed_ids(user_id, [row["eid"] for row in page])
                page = [row for row in page if row["eid"] not in known]
            if page:
                saved = self.client.table("episodes").upsert(
                    [dict(row, user_id=user_id) for row in page],
                    on_conflict="user_id,eid", ignore_duplicates=True,
                ).select("eid").execute().data
                inserted.update(row["eid"] for row in saved)
        return inserted

    def update_episode_status(self, user_id: str, eid: str, status: str,
                               error_message: str = "") -> bool:
        """Update episode status."""
        if not self.client:
            return False
        
        self.client.table("episodes").update({
            "status": status,
            "error_message": error_message,
            "updated_at": datetime.utcnow().isoformat()
        }).eq("user_id", user_id).eq("eid", eid).execute()
        return True
    
    def delete_episode(self, user_id: str, eid: str) -> bool:
        """Delete an episode."""
        if not self.client:
            return False
        
        self.client.table("episodes").delete().eq("user_id", user_id).eq("eid", eid).execute()
        return True
    
    # ==================== Transcripts ====================
    
    def get_transcript(self, user_id: str, episode_id: str) -> Optional[TranscriptRecord]:
        """Get a transcript by episode ID."""
        if not self.client:
            return None
        
        result = self.client.table("transcripts").select("*").eq("user_id", user_id).eq("episode_id", episode_id).execute()
        if not result.data:
            return None
        
        transcript = result.data[0]
        
        # Get ALL segments (Supabase default limit is 1000, so we paginate)
        all_segments = []
        offset = 0
        page_size = 1000
        
        while True:
            segments_result = self.client.table("transcript_segments").select(
                _SEGMENT_FIELDS
            ).eq(
                "transcript_id", transcript["id"]
            ).order("start_time").range(offset, offset + page_size - 1).execute()
            
            if not segments_result.data:
                break
                
            all_segments.extend(segments_result.data)
            
            if len(segments_result.data) < page_size:
                break  # Last page
                
            offset += page_size
        
        segments = [{"start": s["start_time"], "end": s["end_time"], "text": s["text"]} for s in all_segments]
        
        return TranscriptRecord(
            id=transcript["id"],
            user_id=transcript["user_id"],
            episode_id=transcript["episode_id"],
            language=transcript["language"],
            duration=transcript["duration"],
            text=transcript["text"],
            segments=segments
        )
    
    def save_transcript(self, user_id: str, episode_id: str, language: str,
                        duration: float, text: str, segments: List[Dict[str, Any]]) -> bool:
        """Save a transcript with segments."""
        if not self.client:
            return False
        
        from processing_execution import CURRENT
        execution = CURRENT.get()
        if execution and execution.queue_id:
            execution.check()
            result = self.client.rpc('save_processing_transcript', {
                'p_work':execution.queue_id,'p_worker':execution.lease_owner,
                'p_user_id':user_id,'p_episode_id':episode_id,'p_language':language,
                'p_duration':duration,'p_text':text,'p_segments':segments}).execute()
            return bool(result.data)

        # Upsert transcript
        result = self.client.table("transcripts").upsert({
            "user_id": user_id,
            "episode_id": episode_id,
            "language": language,
            "duration": duration,
            "text": text
        }, on_conflict="user_id,episode_id").execute()
        
        if not result.data:
            return False
        
        transcript_id = result.data[0]["id"]
        
        # Delete old segments
        self.client.table("transcript_segments").delete().eq("transcript_id", transcript_id).execute()
        
        # Insert new segments
        if segments:
            segment_rows = [
                {
                    "transcript_id": transcript_id,
                    "start_time": seg.get("start", 0),
                    "end_time": seg.get("end", 0),
                    "text": seg.get("text", "")
                }
                for seg in segments
            ]
            self.client.table("transcript_segments").insert(segment_rows).execute()
        
        return True
    
    def has_transcript(self, user_id: str, episode_id: str) -> bool:
        """Check if a transcript exists."""
        if not self.client:
            return False
        
        result = self.client.table("transcripts").select("id").eq("user_id", user_id).eq("episode_id", episode_id).execute()
        return len(result.data) > 0
    
    def find_shared_transcript(self, episode_id: str, min_duration: float = 0) -> Optional[TranscriptRecord]:
        """
        Find any valid transcript for an episode from any user (shared pool).
        
        This allows reusing transcripts across users since transcript content
        is the same regardless of who requested it.
        
        Args:
            episode_id: The episode ID to find a transcript for
            min_duration: Minimum transcript duration to consider valid (optional)
            
        Returns:
            TranscriptRecord if a valid shared transcript exists, None otherwise
        """
        if not self.client:
            return None
        
        # Find any transcript for this episode, ordered by duration (prefer longest/most complete)
        query = self.client.table("transcripts").select("*").eq("episode_id", episode_id)
        if min_duration > 0:
            query = query.gte("duration", min_duration)
        result = query.order("duration", desc=True).limit(1).execute()
        
        if not result.data:
            return None
        
        transcript = result.data[0]
        
        # Get ALL segments — paginate because PostgREST caps each response
        # at 1000 rows by default, and some transcripts have 7000+ segments.
        all_segments: List[Dict[str, Any]] = []
        offset = 0
        page_size = 1000
        while True:
            segments_result = self.client.table("transcript_segments").select(
                _SEGMENT_FIELDS
            ).eq("transcript_id", transcript["id"]).order("start_time").range(
                offset, offset + page_size - 1
            ).execute()
            if not segments_result.data:
                break
            all_segments.extend(segments_result.data)
            if len(segments_result.data) < page_size:
                break
            offset += page_size

        segments = [
            {
                "start": seg["start_time"],
                "end": seg["end_time"],
                "text": seg["text"]
            }
            for seg in all_segments
        ]
        
        return TranscriptRecord(
            id=transcript["id"],
            user_id=transcript["user_id"],
            episode_id=transcript["episode_id"],
            language=transcript["language"],
            duration=transcript["duration"],
            text=transcript.get("text", ""),
            segments=segments
        )
    
    def copy_transcript_to_user(self, source_transcript: TranscriptRecord, target_user_id: str) -> bool:
        """
        Copy a transcript from one user to another (for sharing).
        
        Args:
            source_transcript: The transcript to copy
            target_user_id: The user ID to copy the transcript to
            
        Returns:
            True if successful, False otherwise
        """
        if not self.client:
            return False
        
        # Check if target user already has this transcript
        existing = self.client.table("transcripts").select("id").eq("user_id", target_user_id).eq("episode_id", source_transcript.episode_id).execute()
        if existing.data:
            return True  # Already exists
        
        # Copy the transcript
        return self.save_transcript(
            target_user_id,
            source_transcript.episode_id,
            source_transcript.language,
            source_transcript.duration,
            source_transcript.text,
            source_transcript.segments
        )
    
    # ==================== Summaries ====================
    
    def get_summary(self, user_id: str, episode_id: str) -> Optional[SummaryRecord]:
        """Get a summary by episode ID with key points via FK join."""
        if not self.client:
            return None

        result = (
            self.client.table("summaries")
            .select("*, summary_key_points(id, topic, summary, original_quote, timestamp)")
            .eq("user_id", user_id)
            .eq("episode_id", episode_id)
            .execute()
        )
        if not result.data:
            return None

        row = result.data[0]
        # A joined relation has no implicit order. Updating an existing point
        # can change its physical row position without changing its reading order.
        kp_list = [
            {key: value for key, value in point.items() if key != "id"}
            for point in sorted(row.get("summary_key_points") or [], key=lambda point: point["id"])
        ]

        return SummaryRecord(
            id=row["id"],
            user_id=row["user_id"],
            episode_id=row["episode_id"],
            title=row["title"],
            overview=row["overview"],
            topics=row.get("topics", []),
            takeaways=row.get("takeaways", []),
            key_points=kp_list,
        )
    
    def get_all_summaries(self, user_id: str) -> List[SummaryRecord]:
        """Get all summaries for a user (lightweight — list view only).

        Excludes heavy `overview`, `takeaways`, and full key-point text since
        the only callers (list endpoints) just use title/topics counts and
        episode_id. Use get_summary() for the full record.
        """
        if not self.client:
            return []

        result = (
            self.client.table("summaries")
            .select("id, user_id, episode_id, title, topics, created_at, summary_key_points(id)")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .execute()
        )

        if not result.data:
            return []

        summaries = []
        for row in result.data:
            kp_list = row.get("summary_key_points") or []

            summaries.append(SummaryRecord(
                id=row["id"],
                user_id=row["user_id"],
                episode_id=row["episode_id"],
                title=row.get("title", ""),
                overview="",
                topics=row.get("topics", []),
                takeaways=[],
                key_points=kp_list,
                created_at=row.get("created_at"),
            ))

        return summaries

    def get_recent_summaries(self, user_id: str, limit: int = 6) -> List[SummaryRecord]:
        """Get a small recent summary list for dashboard cards."""
        if not self.client:
            return []

        result = (
            self.client.table("summaries")
            .select("id, user_id, episode_id, title, topics, created_at, summary_key_points(id)")
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )

        summaries = []
        for row in result.data or []:
            kp_list = row.get("summary_key_points") or []
            summaries.append(SummaryRecord(
                id=row["id"],
                user_id=row["user_id"],
                episode_id=row["episode_id"],
                title=row["title"],
                overview="",
                topics=row.get("topics", []),
                takeaways=[],
                key_points=kp_list,
                created_at=row.get("created_at"),
            ))
        return summaries
    
    def save_summary(self, user_id: str, episode_id: str, title: str, overview: str,
                     topics: List[str], takeaways: List[str],
                     key_points: List[Dict[str, Any]]) -> bool:
        """Save a summary with key points."""
        if not self.client:
            return False
        
        from processing_execution import CURRENT
        execution = CURRENT.get()
        extra = {}
        operation = 'save_user_summary'
        if execution and execution.queue_id:
            execution.check()
            operation = 'save_leased_summary'
            extra = {'p_work':execution.queue_id,'p_worker':execution.lease_owner}
        result = self.client.rpc(operation, {
            **extra,
            "p_user_id": user_id, "p_episode_id": episode_id, "p_title": title,
            "p_overview": overview, "p_topics": topics, "p_takeaways": takeaways,
            "p_key_points": key_points,
        }).execute()
        return bool(result.data)

    def has_summary(self, user_id: str, episode_id: str) -> bool:
        """Check if a summary exists."""
        if not self.client:
            return False
        
        result = self.client.table("summaries").select("id").eq("user_id", user_id).eq("episode_id", episode_id).execute()
        return len(result.data) > 0
    
    def delete_transcript(self, user_id: str, episode_id: str) -> bool:
        """Delete a transcript and its segments."""
        if not self.client:
            return False
        
        # Get transcript ID first
        result = self.client.table("transcripts").select("id").eq("user_id", user_id).eq("episode_id", episode_id).execute()
        if not result.data:
            return False
        
        transcript_id = result.data[0]["id"]
        
        # Delete segments first (foreign key constraint)
        self.client.table("transcript_segments").delete().eq("transcript_id", transcript_id).execute()
        
        # Delete transcript
        self.client.table("transcripts").delete().eq("id", transcript_id).execute()
        return True
    
    def delete_summary(self, user_id: str, episode_id: str) -> bool:
        """Delete a summary and its key points."""
        if not self.client:
            return False
        
        outcome = self.client.rpc('delete_user_podcast_summary', {'p_user':user_id,'p_episode':episode_id}).execute().data
        if outcome == 'busy':
            raise ValueError('Wait for processing to finish or cancel it before deleting the summary.')
        return outcome == 'applied'

    # ==================== Stats ====================
    
    def get_stats(self, user_id: str) -> Dict[str, int]:
        """Get statistics for a user."""
        if not self.client:
            return {"podcasts": 0, "episodes": 0, "transcripts": 0, "summaries": 0}
        
        from concurrent.futures import ThreadPoolExecutor, as_completed
        import time
        
        def count_table(table: str) -> int:
            # Retry logic for transient connection errors
            max_retries = 3
            for attempt in range(max_retries):
                try:
                    result = self.client.table(table).select("id", count="exact", head=True).eq("user_id", user_id).execute()
                    return result.count or 0
                except Exception as e:
                    if attempt < max_retries - 1:
                        time.sleep(0.5 * (attempt + 1))  # Exponential backoff
                        continue
                    # Log but don't crash - return 0 for this table
                    print(f"[Stats] Failed to count {table} after {max_retries} attempts: {e}")
                    return 0
        
        # Execute all count queries in parallel
        tables = ["podcasts", "episodes", "transcripts", "summaries"]
        results = {}
        
        with ThreadPoolExecutor(max_workers=4) as executor:
            futures = {executor.submit(count_table, table): table for table in tables}
            for future in as_completed(futures):
                table = futures[future]
                results[table] = future.result()
        
        return results
    
    # ==================== Batch Operations ====================
    
    def get_transcript_episode_ids(self, user_id: str) -> set:
        """Get set of episode IDs that have transcripts."""
        if not self.client:
            return set()
        result = self.client.table("transcripts").select("episode_id").eq("user_id", user_id).execute()
        return {r["episode_id"] for r in result.data}
    
    def get_summary_episode_ids(self, user_id: str) -> set:
        """Get set of episode IDs that have summaries."""
        if not self.client:
            return set()
        result = self.client.table("summaries").select("episode_id").eq("user_id", user_id).execute()
        return {r["episode_id"] for r in result.data}
    
    def get_all_episode_counts_by_podcast(self, user_id: str) -> Dict[str, int]:
        """Get episode counts for all podcasts in one query."""
        if not self.client:
            return {}
        result = self.client.table("episodes").select("pid").eq("user_id", user_id).execute()
        counts: Dict[str, int] = {}
        for r in result.data:
            pid = r["pid"]
            counts[pid] = counts.get(pid, 0) + 1
        return counts
    
    def get_summarized_counts_by_podcast(self, user_id: str) -> Dict[str, int]:
        """Get counts of episodes with summaries for all podcasts."""
        if not self.client:
            return {}
        
        # Get all episode_ids that have summaries
        summary_result = self.client.table("summaries").select("episode_id").eq("user_id", user_id).execute()
        summary_episode_ids = {r["episode_id"] for r in summary_result.data}
        
        if not summary_episode_ids:
            return {}
        
        # Get pid for each episode that has a summary
        episodes_result = self.client.table("episodes").select("eid, pid").eq("user_id", user_id).execute()
        
        counts: Dict[str, int] = {}
        for ep in episodes_result.data:
            if ep["eid"] in summary_episode_ids:
                pid = ep["pid"]
                counts[pid] = counts.get(pid, 0) + 1
        
        return counts
    
    # ==================== Video Tasks ====================

    _VIDEO_TASK_INSERT_REQUIRED_KEYS = frozenset(
        {"id", "user_id", "url", "platform", "title", "status"}
    )

    def create_video_task(self, user_id: str, task_id: str, task_data: dict) -> str:
        """Create a new video task."""
        if not self.client:
            return task_id

        row = {
            "id": task_id,
            "user_id": user_id,
            "url": task_data.get("url", ""),
            "platform": task_data.get("platform", ""),
            "title": task_data.get("title", ""),
            "status": task_data.get("status", "pending"),
            "style": task_data.get("style", "detailed"),
            "model": task_data.get("model", ""),
            "formats": task_data.get("formats", []),
            "quality": task_data.get("quality", "medium"),
            "video_quality": task_data.get("video_quality", "720"),
            "extras": task_data.get("extras", ""),
            "video_understanding": bool(task_data.get("video_understanding")),
            "video_interval": task_data.get("video_interval", 4),
            "grid_cols": task_data.get("grid_cols", 3),
            "grid_rows": task_data.get("grid_rows", 3),
            "max_output_tokens": task_data.get("max_output_tokens", 0),
        }
        if task_data.get("thumbnail"):
            row["thumbnail"] = task_data["thumbnail"]
        if task_data.get("duration"):
            row["duration"] = task_data["duration"]
        if task_data.get("channel"):
            row["channel"] = task_data["channel"]
        if task_data.get("channel_url"):
            row["channel_url"] = task_data["channel_url"]
        if task_data.get("channel_avatar"):
            row["channel_avatar"] = task_data["channel_avatar"]
        if task_data.get("published_at"):
            row["published_at"] = task_data["published_at"]

        last_err: Optional[Exception] = None
        for _ in range(32):
            try:
                self.client.table("video_tasks").insert(row).execute()
                return task_id
            except Exception as e:
                last_err = e
                msg = str(e)
                m = re.search(r"Could not find the '([^']+)' column", msg)
                if m:
                    bad = m.group(1)
                    if bad in row and bad not in self._VIDEO_TASK_INSERT_REQUIRED_KEYS:
                        row.pop(bad, None)
                        continue
                raise
        if last_err:
            raise last_err
        return task_id

    def count_channel_tasks(self, channel: str, user_id: str) -> int:
        """Count how many tasks exist for a given channel."""
        if not self.client or not user_id or not channel:
            return 0
        result = (
            self.client.table("video_tasks")
            .select("id", count="exact", head=True)
            .eq("user_id", user_id)
            .eq("channel", channel)
            .execute()
        )
        return result.count or 0

    def get_existing_video_urls(self, urls: list, user_id: str, exclude_discovered: bool = False) -> set:
        """Return URLs that already have tasks for this user."""
        if not self.client or not user_id or not urls:
            return set()
        result = (
            self.client.table("video_tasks")
            .select("url,status")
            .eq("user_id", user_id)
            .in_("url", urls)
            .execute()
        )
        return {r["url"] for r in (result.data or []) if not exclude_discovered or r.get("status") != 'discovered'}

    def get_distinct_video_channels(self, user_id: str) -> list:
        """Return distinct channels with their metadata."""
        if not self.client or not user_id:
            return []
        seen = set()
        channels = []
        offset = 0
        while True:
            rows = (self.client.table('video_tasks')
                    .select('channel, channel_url, channel_avatar, platform')
                    .eq('user_id', user_id).neq('channel', '')
                    .order('id').range(offset, offset + 999).execute().data or [])
            for row in rows:
                # Keep original source variants for the route to canonicalize.
                # A matching display name on X and YouTube is not one source.
                key = (row.get('platform'), row.get('channel'), row.get('channel_url'))
                if row.get('channel') and key not in seen:
                    seen.add(key)
                    channels.append(row)
            if len(rows) < 1000:
                return channels
            offset += len(rows)

    def count_distinct_video_channels(self, user_id: str) -> int:
        """Return the number of distinct channels for a user."""
        if not self.client or not user_id:
            return 0
        return len({(row.get('platform'), row.get('channel')) for row in self.get_distinct_video_channels(user_id)})

    def list_video_channels_with_stats(self, user_id: str) -> list:
        """Return one row per channel with total/done counts and latest thumbnail."""
        if not self.client or not user_id:
            return []
        from api.workspace_reads import read_projection
        projected = read_projection(self.client, 'workspace_video_channels', {'owner_id': user_id})
        if projected is not None:
            return projected

        from api.video_channels import aggregate_channels
        cols = "channel,channel_url,channel_avatar,platform,thumbnail,status,updated_at"
        rows = []
        offset = 0
        while True:
            batch = (self.client.table("video_tasks").select(cols)
                     .eq("user_id", user_id).order("id")
                     .range(offset, offset + 999).execute().data or [])
            rows.extend(batch)
            if len(batch) < 1000:
                break
            offset += len(batch)
        return aggregate_channels(rows)

    def list_video_tasks_by_channel(self, channel: str, platform: str, user_id: str) -> list:
        """Return all tasks for a specific channel+platform, ordered newest first."""
        if not self.client or not user_id or not channel:
            return []
        cols = (
            "id, url, platform, title, thumbnail, status, progress, task_dismissed, message,"
            "style, duration, error, channel, channel_url, channel_avatar,"
            "published_at, created_at, updated_at"
        )
        try:
            result = (
                self.client.table("video_tasks")
                .select(cols)
                .eq("user_id", user_id)
                .eq("channel", channel)
                .eq("platform", platform)
                .order("published_at", desc=True, nullsfirst=False)
                .order("created_at", desc=True)
                .execute()
            )
            return [self._video_task_to_dict(r) for r in (result.data or [])]
        except Exception:
            pass
        # Fallback without nullsfirst
        result = (
            self.client.table("video_tasks")
            .select(cols)
            .eq("user_id", user_id)
            .eq("channel", channel)
            .eq("platform", platform)
            .order("created_at", desc=True)
            .execute()
        )
        return [self._video_task_to_dict(r) for r in (result.data or [])]

    def update_video_task(self, task_id: str, updates: dict):
        """Update video task fields."""
        if not self.client:
            return

        allowed = {
            "status", "progress", "message", "markdown", "transcript_json", "task_dismissed",
            "title", "thumbnail", "duration", "error", "model", "platform",
            "source_metadata", "channel", "channel_url", "channel_avatar", "published_at",
            "style", "formats", "quality", "video_quality",
            "extras", "video_understanding", "video_interval", "grid_cols", "grid_rows",
        }
        fields = {k: v for k, v in updates.items() if k in allowed}
        if not fields:
            return
        if "formats" in fields and isinstance(fields["formats"], str):
            try:
                fields["formats"] = json.loads(fields["formats"])
            except (json.JSONDecodeError, TypeError):
                fields["formats"] = []
        fields["updated_at"] = updates.get('updated_at') or datetime.now(timezone.utc).isoformat()
        from processing_execution import CURRENT
        execution = CURRENT.get()
        params = {'p_task': task_id, 'p_patch': fields}
        if execution and execution.queue_id:
            params.update(p_work=execution.queue_id, p_worker=execution.lease_owner,
                          p_user=execution.owner)
        outcome = self.client.rpc('update_video_task_ordered', params).execute().data
        if outcome not in {'applied', 'stale', 'terminal', 'not_found', 'lease_rejected', 'cancel_requested'}:
            raise RuntimeError('Task write was not confirmed')
        return outcome

    def get_video_task_progress(self, task_id: str, user_id: str) -> Optional[dict]:
        """Read the persisted status without note bodies, source metadata or transcript."""
        if not self.client or not user_id:
            return None
        from api.progress_payload import VIDEO_PROGRESS_FIELDS
        columns = ",".join(sorted(VIDEO_PROGRESS_FIELDS - {"started_at"}))
        rows = (self.client.table("video_tasks").select(columns)
                .eq("id", task_id).eq("user_id", user_id).execute().data)
        return rows[0] if rows else None

    def get_video_task(self, task_id: str, user_id: str = None, include_transcript: bool = True,
                       *, with_version_headers: bool = False) -> Optional[dict]:
        """Get a video task by ID."""
        if not self.client:
            return None

        cols = "*" if include_transcript else "id,user_id,url,platform,title,thumbnail,status,progress,task_dismissed,message,markdown,source_metadata,style,model,formats,quality,video_quality,extras,video_understanding,video_interval,grid_cols,grid_rows,duration,error,channel,channel_url,channel_avatar,published_at,created_at,updated_at"
        if with_version_headers:
            if not user_id:
                return None
            # One ownership-filtered snapshot. The default left join keeps tasks
            # without any versions, including new and in-progress tasks.
            cols += ",versions:video_task_versions(id,task_id,style,model_name,created_at)"
        query = self.client.table("video_tasks").select(cols).eq("id", task_id)
        if with_version_headers:
            query = query.order("created_at", desc=True, foreign_table="versions")
        if user_id:
            query = query.eq("user_id", user_id)
        result = query.execute()
        if not result.data:
            return None
        return self._video_task_to_dict(result.data[0])

    def get_video_task_by_url(self, url: str, user_id: str = None) -> Optional[dict]:
        """Get a video task by URL (lightweight — for duplicate-check only).

        Excludes the heavy `markdown` and `transcript_json` columns (~16 KB
        per row) since callers only need id/title/published_at to detect
        existing tasks before kicking off work.
        """
        if not self.client or not url:
            return None
        cols = (
            "id, url, platform, title, thumbnail, status, progress, task_dismissed, message,"
            "style, duration, error, channel, channel_url, channel_avatar,"
            "published_at, created_at, updated_at"
        )
        query = self.client.table("video_tasks").select(cols).eq("url", url)
        if user_id:
            query = query.eq("user_id", user_id)
        result = query.limit(1).execute()
        if not result.data:
            return None
        return self._video_task_to_dict(result.data[0])

    def list_video_tasks(self, user_id: str, limit: int = 2000) -> List[dict]:
        """List all video tasks for a user (only columns needed for list UI)."""
        if not self.client:
            return []

        cols = (
            "id, url, platform, title, thumbnail, status, progress, task_dismissed, message,"
            "style, duration, error, channel, channel_url, channel_avatar,"
            "published_at, created_at, updated_at"
        )
        try:
            # Order by published_at DESC (NULLs last via nullsfirst=False),
            # then created_at DESC for local/podcast uploads with no published_at.
            # This keeps platform videos (YouTube/Bilibili) in their original
            # publish order while locals sort by upload time after them.
            result = (
                self.client.table("video_tasks")
                .select(cols)
                .eq("user_id", user_id)
                .order("published_at", desc=True, nullsfirst=False)
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
            return [self._video_task_to_dict(r) for r in result.data]
        except Exception:
            pass

        # Fallback: nullsfirst not supported by this postgrest version —
        # fetch by created_at and re-sort in Python using published_at for
        # normal videos and created_at for local/podcast uploads.
        cols_fallback = (
            "id, url, platform, title, thumbnail, status, progress, task_dismissed, message,"
            "style, duration, error, channel, channel_url, channel_avatar,"
            "created_at, updated_at"
        )
        result = (
            self.client.table("video_tasks")
            .select(cols_fallback)
            .eq("user_id", user_id)
            .order("created_at", desc=True)
            .limit(limit)
            .execute()
        )
        return [self._video_task_to_dict(r) for r in result.data]

    def list_video_progress(self, user_id: str, known_ids: list[str] = ()) -> List[dict]:
        """Small progress snapshot, independent of the saved video library."""
        if not self.client or not user_id:
            return []
        columns = 'id,url,platform,title,thumbnail,status,progress,task_dismissed,message,error,channel,channel_url,channel_avatar,duration,created_at,updated_at'
        terminal = ['success', 'failed', 'cancelled', 'discovered']
        def query():
            return self.client.table('video_tasks').select(columns).eq('user_id', user_id)
        active = query().not_.in_('status', terminal).order('updated_at', desc=True).limit(200).execute().data or []
        recent = query().in_('status', terminal[:3]).order('updated_at', desc=True).limit(10).execute().data or []
        rows = {row['id']: row for row in [*recent, *active]}
        missing = [task_id for task_id in known_ids[:100] if task_id not in rows]
        if missing:
            rows.update({row['id']: row for row in (query().in_('id', missing).execute().data or [])})
        return [dict(row) for row in rows.values()]

    def list_recent_success_video_tasks(self, user_id: str, limit: int = 6) -> List[dict]:
        """List recent successful video tasks for dashboard cards."""
        if not self.client:
            return []

        cols = (
            "id, url, platform, title, thumbnail, status, progress, task_dismissed, message,"
            "style, duration, error, channel, channel_url, channel_avatar,"
            "published_at, created_at, updated_at"
        )
        try:
            result = (
                self.client.table("video_tasks")
                .select(cols)
                .eq("user_id", user_id)
                .eq("status", "success")
                .order("updated_at", desc=True)
                .limit(limit)
                .execute()
            )
        except Exception:
            result = (
                self.client.table("video_tasks")
                .select(cols)
                .eq("user_id", user_id)
                .eq("status", "success")
                .order("created_at", desc=True)
                .limit(limit)
                .execute()
            )
        return [self._video_task_to_dict(r) for r in (result.data or [])]

    def count_video_tasks(self, user_id: str) -> dict:
        """Return total and completed video task counts (cheap COUNT query)."""
        if not self.client or not user_id:
            return {"total": 0, "completed": 0}
        total_r = (
            self.client.table("video_tasks")
            .select("id", count="exact", head=True)
            .eq("user_id", user_id)
            .execute()
        )
        done_r = (
            self.client.table("video_tasks")
            .select("id", count="exact", head=True)
            .eq("user_id", user_id)
            .eq("status", "success")
            .execute()
        )
        return {"total": total_r.count or 0, "completed": done_r.count or 0}

    def delete_video_task(self, task_id: str, user_id: str = None) -> bool:
        """Delete a video task and its versions."""
        if not self.client or not user_id:
            return False

        # Versions are CASCADE deleted via FK
        query = self.client.table("video_tasks").delete().eq("id", task_id).eq("user_id", user_id)
        result = query.execute()
        return bool(result.data)

    def delete_video_channel(self, channel: str, user_id: str = None) -> int:
        """Delete all video tasks for a channel."""
        if not self.client or not channel or not user_id:
            return 0
        if channel == "__unknown__":
            empty_query = self.client.table("video_tasks").delete().eq("channel", "")
            null_query = self.client.table("video_tasks").delete().is_("channel", "null")
            if user_id:
                empty_query = empty_query.eq("user_id", user_id)
                null_query = null_query.eq("user_id", user_id)
            empty_result = empty_query.execute()
            null_result = null_query.execute()
            return len(empty_result.data or []) + len(null_result.data or [])

        query = self.client.table("video_tasks").delete().eq("channel", channel)
        if user_id:
            query = query.eq("user_id", user_id)
        result = query.execute()
        return len(result.data) if result.data else 0

    def add_video_task_version(self, task_id: str, version_id: str,
                               content: str, style: str = "", model_name: str = "") -> str:
        """Add a version to a video task."""
        if not self.client:
            return version_id

        self.client.table("video_task_versions").insert({
            "id": version_id,
            "task_id": task_id,
            "content": content,
            "style": style,
            "model_name": model_name,
        }).execute()
        return version_id

    def get_video_task_versions(self, task_id: str, include_content: bool = True) -> List[dict]:
        """Get all versions for a video task."""
        if not self.client:
            return []

        result = (
            self.client.table("video_task_versions")
            .select("*" if include_content else "id,task_id,style,model_name,created_at")
            .eq("task_id", task_id)
            .order("created_at", desc=True)
            .execute()
        )
        return [dict(r) for r in result.data]

    def get_video_task_version(self, task_id: str, version_id: str) -> Optional[dict]:
        if not self.client:
            return None
        rows = self.client.table("video_task_versions").select("*").eq("task_id", task_id).eq("id", version_id).limit(1).execute().data or []
        return dict(rows[0]) if rows else None

    @staticmethod
    def _video_task_to_dict(row: dict) -> dict:
        """Convert a Supabase video_tasks row to the dict format expected by the app."""
        d = dict(row)
        # formats is already JSONB in Supabase, comes back as list
        if isinstance(d.get("formats"), str):
            import json as _json
            try:
                d["formats"] = _json.loads(d["formats"])
            except (ValueError, TypeError):
                d["formats"] = []
        # Parse transcript_json
        transcript_json = d.get("transcript_json", "")
        if transcript_json:
            import json as _json
            try:
                d["transcript"] = _json.loads(transcript_json)
            except (ValueError, TypeError):
                d["transcript"] = None
        else:
            d["transcript"] = None
        d.pop("transcript_json", None)
        # Ensure boolean
        d["video_understanding"] = bool(d.get("video_understanding"))
        return d

    def get_truncated_transcripts(self, user_id: str, threshold: float = 0.95) -> List[Dict[str, Any]]:
        """
        Find transcripts that appear to be truncated.
        
        A transcript is considered truncated if its duration is less than
        threshold (default 95%) of the episode's expected duration.
        
        Returns list of dicts with episode_id, episode_title, episode_duration, 
        transcript_duration, and percentage.
        """
        if not self.client:
            return []
        
        # Get all transcripts with duration and ID
        transcripts_result = self.client.table("transcripts").select(
            "id, episode_id, duration"
        ).eq("user_id", user_id).execute()
        
        if not transcripts_result.data:
            return []
        
        transcript_info = {
            r["episode_id"]: {"id": r["id"], "duration": r["duration"]} 
            for r in transcripts_result.data
        }
        
        # Get max segment end_time for each transcript to verify actual duration
        # This is more reliable than the duration field
        segment_max_times = {}
        for episode_id, info in transcript_info.items():
            transcript_id = info["id"]
            segments_result = self.client.table("transcript_segments").select(
                "end_time"
            ).eq("transcript_id", transcript_id).order("end_time", desc=True).limit(1).execute()
            
            if segments_result.data:
                segment_max_times[episode_id] = segments_result.data[0]["end_time"]
        
        # Get all episodes with duration
        episodes_result = self.client.table("episodes").select(
            "eid, pid, title, duration"
        ).eq("user_id", user_id).execute()
        
        truncated = []
        for ep in episodes_result.data:
            episode_duration = ep["duration"]
            
            # Skip episodes without transcripts
            if ep["eid"] not in transcript_info:
                continue
            
            # Get transcript duration - prefer segment max time, fallback to duration field
            transcript_duration = segment_max_times.get(ep["eid"]) or transcript_info[ep["eid"]]["duration"] or 0
            
            if transcript_duration <= 0:
                continue
            
            # If episode duration is 0 or very small, try to detect based on transcript being too short
            # (less than 10 minutes for a transcript with content suggests truncation if episode should be longer)
            if episode_duration <= 0:
                # Can't compare without episode duration, skip
                continue
            
            percentage = transcript_duration / episode_duration
            if percentage < threshold:
                truncated.append({
                    "episode_id": ep["eid"],
                    "pid": ep["pid"],
                    "episode_title": ep["title"],
                    "episode_duration": episode_duration,
                    "transcript_duration": round(transcript_duration, 1),
                    "percentage": round(percentage * 100, 1),
                })
        
        return truncated


# Singleton instance
_supabase_db: Optional[SupabaseDatabase] = None


def get_supabase_database() -> Optional[SupabaseDatabase]:
    """Get the Supabase database instance."""
    global _supabase_db
    if not USE_SUPABASE:
        return None
    if _supabase_db is None:
        _supabase_db = SupabaseDatabase()
    return _supabase_db
