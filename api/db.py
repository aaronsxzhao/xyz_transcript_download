"""
Database abstraction layer.

Provides a unified interface for database operations that works with both
SQLite (local) and Supabase (cloud) backends.

Resource Sharing Model:
=======================
Some resources can be shared between users to avoid redundant processing,
while others are user-specific.

SHARED RESOURCES (can be reused across users):
- **Transcripts**: Same audio = same transcript. When user B requests a 
  transcript that user A already processed, the system checks for a valid
  existing transcript (>= 85% coverage) and copies it to user B's data.
  This saves Whisper API calls and processing time.
  
- **Audio files**: Stored by episode ID, shared across all users. Audio
  content is identical regardless of who downloads it.

USER-SPECIFIC RESOURCES (not shared):
- **Summaries**: Users may have different LLM settings (model, max_output_tokens,
  language preferences), so summaries are generated per-user even if using
  a shared transcript.
  
- **Podcast/Episode subscriptions**: Each user manages their own podcast
  subscriptions and episode lists.
  
- **Processing jobs**: Job status and history are scoped per-user.

- **New episode notifications**: Each user sees new episodes only from
  their subscribed podcasts.
"""
from typing import Optional, List, Dict, Any
from dataclasses import dataclass
from config import USE_SUPABASE, DATA_DIR
from api.storage_paths import storage_path
from datetime import datetime, timezone
import json
import os
from source_access import source_status as classify_source_status


@dataclass
class PodcastData:
    """Unified podcast data structure."""
    id: int
    pid: str
    title: str
    author: str = ""
    description: str = ""
    cover_url: str = ""
    user_id: Optional[str] = None
    platform: str = "xiaoyuzhou"
    feed_url: str = ""


@dataclass
class EpisodeData:
    """Unified episode data structure."""
    id: int
    eid: str
    pid: str
    podcast_id: int
    title: str
    description: str = ""
    duration: int = 0
    pub_date: str = ""
    audio_url: str = ""
    status: str = "pending"
    user_id: Optional[str] = None
    created_at: str = ""
    source_status: str = "unknown"


@dataclass
class TranscriptData:
    """Unified transcript data structure."""
    episode_id: str
    language: str
    duration: float
    text: str
    segments: List[Dict[str, Any]]


@dataclass
class SummaryData:
    """Unified summary data structure."""
    episode_id: str
    title: str
    overview: str
    topics: List[str]
    takeaways: List[str]
    key_points: List[Dict[str, Any]]
    created_at: str = ""


class DatabaseInterface:
    """
    Unified database interface that routes to the appropriate backend.
    
    Usage:
        db = get_db(user_id)  # user_id is optional
        podcasts = db.get_all_podcasts()
    """
    
    def __init__(self, user_id: Optional[str] = None):
        self.user_id = user_id
        self.use_supabase = USE_SUPABASE
        self._db = None
        # Supabase queries with user_id=None will fail; flag to return empty results
        self._anonymous_supabase = USE_SUPABASE and user_id is None
    
    @property
    def db(self):
        """Lazy load the appropriate database backend."""
        if self._db is None:
            if self.use_supabase:
                from api.supabase_db import get_supabase_database
                self._db = get_supabase_database()
            else:
                from database import get_database
                self._db = get_database()
        return self._db
    
    # ==================== Podcasts ====================

    def get_episode_annotations(self, episode_ids: List[str]) -> dict:
        """Load status/counts for only the visible episode page."""
        if self._anonymous_supabase or not episode_ids:
            return {}
        if self.use_supabase:
            return self.db.get_episode_annotations(self.user_id, episode_ids)
        transcripts = self.get_transcript_episode_ids()
        summaries = self.get_summary_episode_ids()
        result = {}
        for eid in episode_ids:
            summary = self.get_summary(eid) if eid in summaries else None
            result[eid] = {"has_transcript": eid in transcripts, "has_summary": summary is not None,
                           "topics_count": len(summary.topics) if summary else 0,
                           "key_points_count": len(summary.key_points) if summary else 0}
        return result

    def get_summary_podcast_metadata(self, episode_ids: List[str]) -> dict:
        """Resolve all summary cards' podcast metadata in one cloud query."""
        if self._anonymous_supabase:
            return {}
        if self.use_supabase:
            return self.db.get_summary_podcast_metadata(self.user_id, episode_ids)
        result, podcasts = {}, {}
        for eid in episode_ids:
            episode = self.get_episode(eid)
            if episode:
                if episode.pid not in podcasts:
                    podcasts[episode.pid] = self.get_podcast(episode.pid)
                podcast = podcasts[episode.pid]
                if podcast:
                    result[eid] = (podcast.title, podcast.cover_url)
        return result
    
    def get_all_podcasts(self) -> List[PodcastData]:
        """Get all podcasts."""
        if self._anonymous_supabase:
            return []
        if self.use_supabase:
            records = self.db.get_all_podcasts(self.user_id)
        else:
            records = self.db.get_all_podcasts()
        
        return [
            PodcastData(
                id=r.id,
                pid=r.pid,
                title=r.title,
                author=getattr(r, 'author', ''),
                description=getattr(r, 'description', ''),
                cover_url=getattr(r, 'cover_url', ''),
                user_id=self.user_id,
                platform=getattr(r, 'platform', 'xiaoyuzhou'),
                feed_url=getattr(r, 'feed_url', ''),
            )
            for r in records
        ]
    
    def get_podcast(self, pid: str) -> Optional[PodcastData]:
        """Get a podcast by pid."""
        if self._anonymous_supabase:
            return None
        if self.use_supabase:
            r = self.db.get_podcast(self.user_id, pid)
        else:
            r = self.db.get_podcast(pid)
        
        if not r:
            return None
        
        return PodcastData(
            id=r.id,
            pid=r.pid,
            title=r.title,
            author=getattr(r, 'author', ''),
            description=getattr(r, 'description', ''),
            cover_url=getattr(r, 'cover_url', ''),
            user_id=self.user_id,
            platform=getattr(r, 'platform', 'xiaoyuzhou'),
            feed_url=getattr(r, 'feed_url', ''),
        )
    
    def add_podcast(self, pid: str, title: str, author: str = "", 
                    description: str = "", cover_url: str = "",
                    platform: str = "xiaoyuzhou", feed_url: str = "") -> Optional[int]:
        """Add a new podcast."""
        if self.use_supabase:
            return self.db.add_podcast(self.user_id, pid, title, author, description, cover_url, platform, feed_url)
        else:
            return self.db.add_podcast(pid, title, author, description, cover_url, platform, feed_url)
    
    def delete_podcast(self, pid: str) -> bool:
        """Delete a podcast."""
        if self.use_supabase:
            return self.db.delete_podcast(self.user_id, pid)
        else:
            return self.db.delete_podcast(pid)
    
    def update_podcast_cover(self, pid: str, cover_url: str) -> bool:
        """Update podcast cover URL."""
        if self.use_supabase:
            return self.db.update_podcast_cover(self.user_id, pid, cover_url)
        else:
            return self.db.update_podcast_cover(pid, cover_url)
    
    def update_podcast_checked(self, pid: str) -> bool:
        """Update the last checked timestamp for a podcast."""
        if self.use_supabase:
            return self.db.update_podcast_checked(self.user_id, pid)
        else:
            self.db.update_podcast_checked(pid)
            return True
    
    def force_delete_podcast(self, pid: str) -> bool:
        """Force delete a podcast by pid."""
        if self.use_supabase:
            return self.db.delete_podcast(self.user_id, pid)
        else:
            return self.db.force_delete_podcast_by_pid(pid)
    
    # ==================== Episodes ====================
    
    def get_episodes_by_podcast(self, pid: str, offset: int = 0, limit: Optional[int] = None) -> List[EpisodeData]:
        """Get all episodes for a podcast."""
        if self._anonymous_supabase:
            return []
        if self.use_supabase:
            records = self.db.get_episodes_by_podcast(self.user_id, pid, offset=offset, limit=limit)
        else:
            records = self.db.get_episodes_by_podcast(pid, offset=offset, limit=limit)
        
        access = self._episode_source_statuses([r.eid for r in records])
        return [
            EpisodeData(
                id=r.id,
                eid=r.eid,
                pid=r.pid,
                podcast_id=getattr(r, 'podcast_id', 0),
                title=r.title,
                description=getattr(r, 'description', ''),
                duration=getattr(r, 'duration', 0),
                pub_date=getattr(r, 'pub_date', ''),
                audio_url=getattr(r, 'audio_url', ''),
                status=getattr(r.status, 'value', r.status),
                user_id=self.user_id,
                source_status=classify_source_status(getattr(r,"audio_url",""),access.get(r.eid,getattr(r,"source_status","unknown"))),
                created_at=getattr(r, 'created_at', '') or '',
            )
            for r in records
        ]
    
    def get_episode(self, eid: str) -> Optional[EpisodeData]:
        """Get an episode by eid."""
        if self._anonymous_supabase:
            return None
        if self.use_supabase:
            r = self.db.get_episode(self.user_id, eid)
        else:
            r = self.db.get_episode(eid)
        
        if not r:
            return None
        
        access = self._episode_source_statuses([r.eid])
        return EpisodeData(
            id=r.id,
            eid=r.eid,
            pid=r.pid,
            podcast_id=getattr(r, 'podcast_id', 0),
            title=r.title,
            description=getattr(r, 'description', ''),
            duration=getattr(r, 'duration', 0),
            pub_date=getattr(r, 'pub_date', ''),
            audio_url=getattr(r, 'audio_url', ''),
            status=getattr(r.status, 'value', r.status),
            user_id=self.user_id,
            source_status=classify_source_status(getattr(r,"audio_url",""),access.get(r.eid,getattr(r,"source_status","unknown"))),
            created_at=getattr(r, 'created_at', '') or '',
        )
    
    def episode_exists(self, eid: str) -> bool:
        """Check if an episode exists in the database."""
        if self.use_supabase:
            return self.db.episode_exists(self.user_id, eid)
        else:
            return self.db.episode_exists(eid)
    
    def add_episode(self, eid: str, pid: str, podcast_id: int, title: str,
                    description: str = "", duration: int = 0, pub_date: str = "",
                    audio_url: str = "") -> Optional[int]:
        """Add a new episode."""
        if self.use_supabase:
            return self.db.add_episode(
                self.user_id, podcast_id, eid, pid, title,
                description, duration, pub_date, audio_url
            )
        else:
            return self.db.add_episode(
                eid, pid, podcast_id, title,
                description, duration, pub_date, audio_url
            )
    
    def saved_feed_ids(self, eids):
        if self.use_supabase:
            return self.db.saved_feed_ids(self.user_id, eids)
        return self.db.saved_feed_ids(eids)

    def add_feed_episodes(self, podcast_id, pid, episodes, *, prechecked=False):
        """Return just the rows this call inserted, in feed order, once per ID."""
        unique = {}
        for ep in episodes:
            if not ep.eid or (ep.pid and ep.pid != pid):
                raise ValueError("Feed episode has no ID or belongs to a different podcast")
            unique.setdefault(ep.eid, ep)
        if not unique:
            return []
        rows = [dict(podcast_id=podcast_id, pid=pid, eid=ep.eid, title=ep.title,
                     description=ep.description, duration=ep.duration, pub_date=ep.pub_date,
                     audio_url=ep.audio_url) for ep in unique.values()]
        if self.use_supabase:
            if not self.user_id:
                raise ValueError("Cannot save episodes without an account")
            inserted = self.db.insert_feed_rows(self.user_id, rows, prechecked=prechecked)
        else:
            inserted = self.db.insert_feed_rows(rows)
        return [ep for eid, ep in unique.items() if eid in inserted]

    def _episode_source_statuses(self, eids: List[str]) -> dict:
        if not self.use_supabase or not self.user_id or not eids:
            return {}
        try:
            rows = self.db.client.table('episode_source_access').select('eid,status').eq('user_id',self.user_id).in_('eid',eids).execute().data or []
            return {row['eid']:row['status'] for row in rows}
        except Exception as exc:
            # Rolling release: the additive migration is applied after the
            # compatible application is live. Never mask real service failures.
            if getattr(exc,'code',None) in {'PGRST205','42P01'}:
                return {}
            raise

    def set_episode_source_status(self, eid: str, status: str) -> None:
        from source_access import MESSAGES
        if status not in {*MESSAGES,'available','unknown'}:
            raise ValueError('Invalid source status')
        if self.use_supabase:
            self.db.client.table('episode_source_access').upsert({'user_id':self.user_id,'eid':eid,'status':status},on_conflict='user_id,eid').execute()
        else:
            with self.db._get_connection() as conn:
                conn.execute('UPDATE episodes SET source_status=? WHERE eid=?',(status,eid))
                conn.commit()

    def delete_episode(self, eid: str) -> bool:
        """Delete an episode."""
        if self.use_supabase:
            return self.db.delete_episode(self.user_id, eid)
        else:
            return self.db.delete_episode(eid)
    
    # ==================== Transcripts ====================
    
    def get_transcript(self, episode_id: str) -> Optional[TranscriptData]:
        """Get transcript for an episode."""
        if self._anonymous_supabase:
            return None
        if self.use_supabase:
            r = self.db.get_transcript(self.user_id, episode_id)
            if r:
                return TranscriptData(
                    episode_id=r.episode_id,
                    language=r.language,
                    duration=r.duration,
                    text=r.text,
                    segments=r.segments,
                )
        else:
            # Load from file
            transcript_path = storage_path(DATA_DIR, "transcripts", f"{episode_id}.json")
            if transcript_path.exists():
                with open(transcript_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return TranscriptData(
                    episode_id=data.get("episode_id", episode_id),
                    language=data.get("language", "zh"),
                    duration=data.get("duration", 0),
                    text=data.get("text", ""),
                    segments=data.get("segments", []),
                )
        return None
    
    def has_transcript(self, episode_id: str) -> bool:
        """Check if episode has a transcript."""
        if self.use_supabase:
            return self.db.has_transcript(self.user_id, episode_id)
        else:
            transcript_path = storage_path(DATA_DIR, "transcripts", f"{episode_id}.json")
            return transcript_path.exists()
    
    def save_transcript(self, transcript_data: TranscriptData) -> bool:
        """Save a transcript."""
        if self.use_supabase:
            return self.db.save_transcript(
                self.user_id,
                transcript_data.episode_id,
                transcript_data.language,
                transcript_data.duration,
                transcript_data.text,
                transcript_data.segments,
            )
        else:
            # Save to file
            transcripts_dir = DATA_DIR / "transcripts"
            transcripts_dir.mkdir(parents=True, exist_ok=True)
            transcript_path = storage_path(DATA_DIR, "transcripts", f"{transcript_data.episode_id}.json")
            data = {
                "episode_id": transcript_data.episode_id,
                "language": transcript_data.language,
                "duration": transcript_data.duration,
                "text": transcript_data.text,
                "segments": transcript_data.segments,
            }
            import tempfile
            from pathlib import Path
            temporary = None
            try:
                with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=transcripts_dir,
                                                 suffix=".tmp", delete=False) as f:
                    temporary = Path(f.name)
                    json.dump(data, f, ensure_ascii=False, indent=2)
                temporary.replace(transcript_path)
            finally:
                if temporary is not None:
                    temporary.unlink(missing_ok=True)
            return True
    
    def delete_transcript(self, episode_id: str) -> bool:
        """Delete transcript for an episode."""
        if self.use_supabase:
            return self.db.delete_transcript(self.user_id, episode_id)
        else:
            transcript_path = storage_path(DATA_DIR, "transcripts", f"{episode_id}.json")
            if transcript_path.exists():
                transcript_path.unlink()
                return True
            return False
    
    def find_shared_transcript(self, episode_id: str, min_duration: float = 0) -> Optional[TranscriptData]:
        """
        Find any valid transcript for an episode from any user (shared pool).
        
        Transcripts can be shared because the audio content is the same
        regardless of who requested the transcription.
        
        Args:
            episode_id: The episode ID to find a transcript for
            min_duration: Minimum transcript duration to consider valid
            
        Returns:
            TranscriptData if found, None otherwise
        """
        if self.use_supabase:
            record = self.db.find_shared_transcript(episode_id, min_duration)
            if record:
                return TranscriptData(
                    episode_id=record.episode_id,
                    language=record.language,
                    duration=record.duration,
                    text=record.text,
                    segments=record.segments,
                )
        else:
            # In local mode, transcripts are already shared (single user)
            return self.get_transcript(episode_id)
        return None
    
    def copy_shared_transcript(self, episode_id: str, min_duration: float = 0) -> Optional[TranscriptData]:
        """
        Find and copy a shared transcript to the current user's data.
        
        This allows reusing transcripts across users to avoid redundant
        Whisper API calls for the same episode.
        
        Args:
            episode_id: The episode ID
            min_duration: Minimum duration to consider valid
            
        Returns:
            TranscriptData if found and copied, None otherwise
        """
        if self.use_supabase:
            # Find shared transcript
            record = self.db.find_shared_transcript(episode_id, min_duration)
            if record and record.user_id != self.user_id:
                # Copy to current user
                if self.db.copy_transcript_to_user(record, self.user_id):
                    return TranscriptData(
                        episode_id=record.episode_id,
                        language=record.language,
                        duration=record.duration,
                        text=record.text,
                        segments=record.segments,
                    )
            elif record:
                # Already owned by current user
                return TranscriptData(
                    episode_id=record.episode_id,
                    language=record.language,
                    duration=record.duration,
                    text=record.text,
                    segments=record.segments,
                )
        else:
            # Local mode - transcripts already shared
            return self.get_transcript(episode_id)
        return None
    
    # ==================== Summaries ====================
    
    def get_summary(self, episode_id: str) -> Optional[SummaryData]:
        """Get summary for an episode."""
        if self._anonymous_supabase:
            return None
        if self.use_supabase:
            r = self.db.get_summary(self.user_id, episode_id)
            if r:
                return SummaryData(
                    episode_id=r.episode_id,
                    title=r.title,
                    overview=r.overview,
                    topics=r.topics,
                    takeaways=r.takeaways,
                    key_points=r.key_points,
                )
        else:
            # Load from file
            summary_path = storage_path(DATA_DIR, "summaries", f"{episode_id}.json")
            if summary_path.exists():
                with open(summary_path, "r", encoding="utf-8") as f:
                    data = json.load(f)
                return SummaryData(
                    episode_id=data.get("episode_id", episode_id),
                    title=data.get("title", ""),
                    overview=data.get("overview", ""),
                    topics=data.get("topics", []),
                    takeaways=data.get("takeaways", []),
                    key_points=data.get("key_points", []),
                )
        return None
    
    def get_all_summaries(self) -> List[SummaryData]:
        """Get all summaries."""
        if self._anonymous_supabase:
            return []
        if self.use_supabase:
            records = self.db.get_all_summaries(self.user_id)
            return [
                SummaryData(
                    episode_id=r.episode_id,
                    title=r.title,
                    overview=r.overview,
                    topics=r.topics,
                    takeaways=r.takeaways,
                    key_points=r.key_points,
                    created_at=r.created_at or "",
                )
                for r in records
            ]
        else:
            summaries_dir = DATA_DIR / "summaries"
            results = []
            if summaries_dir.exists():
                for path in summaries_dir.glob("*.json"):
                    try:
                        with open(path, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        mtime = os.path.getmtime(path)
                        created = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
                        results.append(SummaryData(
                            episode_id=data.get("episode_id", path.stem),
                            title=data.get("title", ""),
                            overview=data.get("overview", ""),
                            topics=data.get("topics", []),
                            takeaways=data.get("takeaways", []),
                            key_points=data.get("key_points", []),
                            created_at=created,
                        ))
                    except (json.JSONDecodeError, IOError):
                        continue
            results.sort(key=lambda s: s.created_at, reverse=True)
            return results

    def get_recent_summaries(self, limit: int = 6) -> List[SummaryData]:
        """Get the most recent summaries for lightweight dashboard views."""
        if self._anonymous_supabase:
            return []
        if self.use_supabase:
            records = self.db.get_recent_summaries(self.user_id, limit)
            return [
                SummaryData(
                    episode_id=r.episode_id,
                    title=r.title,
                    overview=r.overview,
                    topics=r.topics,
                    takeaways=r.takeaways,
                    key_points=r.key_points,
                    created_at=r.created_at or "",
                )
                for r in records
            ]

        summaries_dir = DATA_DIR / "summaries"
        results = []
        if summaries_dir.exists():
            paths = sorted(
                summaries_dir.glob("*.json"),
                key=lambda p: p.stat().st_mtime,
                reverse=True,
            )[:limit]
            for path in paths:
                try:
                    with open(path, "r", encoding="utf-8") as f:
                        data = json.load(f)
                    mtime = os.path.getmtime(path)
                    created = datetime.fromtimestamp(mtime, tz=timezone.utc).isoformat()
                    results.append(SummaryData(
                        episode_id=data.get("episode_id", path.stem),
                        title=data.get("title", ""),
                        overview=data.get("overview", ""),
                        topics=data.get("topics", []),
                        takeaways=data.get("takeaways", []),
                        key_points=data.get("key_points", []),
                        created_at=created,
                    ))
                except (json.JSONDecodeError, IOError, OSError):
                    continue
        return results
    
    def has_summary(self, episode_id: str) -> bool:
        """Check if episode has a summary."""
        if self._anonymous_supabase:
            return False
        if self.use_supabase:
            return self.db.has_summary(self.user_id, episode_id)
        else:
            summary_path = storage_path(DATA_DIR, "summaries", f"{episode_id}.json")
            return summary_path.exists()
    
    def save_summary(self, summary_data: SummaryData) -> bool:
        """Save a summary."""
        if self._anonymous_supabase:
            return False
        if self.use_supabase:
            return self.db.save_summary(
                self.user_id,
                summary_data.episode_id,
                summary_data.title,
                summary_data.overview,
                summary_data.topics,
                summary_data.takeaways,
                summary_data.key_points,
            )
        else:
            # Save to file
            summaries_dir = DATA_DIR / "summaries"
            summaries_dir.mkdir(parents=True, exist_ok=True)
            summary_path = storage_path(DATA_DIR, "summaries", f"{summary_data.episode_id}.json")
            data = {
                "episode_id": summary_data.episode_id,
                "title": summary_data.title,
                "overview": summary_data.overview,
                "topics": summary_data.topics,
                "takeaways": summary_data.takeaways,
                "key_points": summary_data.key_points,
            }
            import tempfile
            from pathlib import Path
            with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=summaries_dir, suffix=".tmp", delete=False) as f:
                temporary = Path(f.name)
                json.dump(data, f, ensure_ascii=False, indent=2)
            try:
                temporary.replace(summary_path)
            finally:
                temporary.unlink(missing_ok=True)
            return True
    
    def delete_summary(self, episode_id: str) -> bool:
        """Delete summary for an episode."""
        if self._anonymous_supabase:
            return False
        if self.use_supabase:
            return self.db.delete_summary(self.user_id, episode_id)
        else:
            summary_path = storage_path(DATA_DIR, "summaries", f"{episode_id}.json")
            if summary_path.exists():
                summary_path.unlink()
                return True
            return False
    
    # ==================== Stats ====================
    
    def get_stats(self) -> Dict[str, int]:
        """Get statistics."""
        if self._anonymous_supabase:
            return {"podcasts": 0, "episodes": 0, "transcripts": 0, "summaries": 0}
        if self.use_supabase:
            return self.db.get_stats(self.user_id)
        else:
            podcasts = self.db.get_all_podcasts()
            total_episodes = sum(
                len(self.db.get_episodes_by_podcast(p.pid)) for p in podcasts
            )
            
            transcripts_dir = DATA_DIR / "transcripts"
            summaries_dir = DATA_DIR / "summaries"
            
            return {
                "podcasts": len(podcasts),
                "episodes": total_episodes,
                "transcripts": len(list(transcripts_dir.glob("*.json"))) if transcripts_dir.exists() else 0,
                "summaries": len(list(summaries_dir.glob("*.json"))) if summaries_dir.exists() else 0,
            }
    
    # ==================== Batch Operations (Performance) ====================
    
    def get_episode_counts_by_podcast(self) -> Dict[str, int]:
        """Get episode counts for all podcasts in one query."""
        if self._anonymous_supabase:
            return {}
        if self.use_supabase:
            return self.db.get_all_episode_counts_by_podcast(self.user_id)
        else:
            # Local: count from database
            podcasts = self.db.get_all_podcasts()
            return {
                p.pid: len(self.db.get_episodes_by_podcast(p.pid))
                for p in podcasts
            }
    
    def get_transcript_episode_ids(self) -> set:
        """Get set of episode IDs that have transcripts."""
        if self._anonymous_supabase:
            return set()
        if self.use_supabase:
            return self.db.get_transcript_episode_ids(self.user_id)
        else:
            # Local: check filesystem
            transcripts_dir = DATA_DIR / "transcripts"
            if not transcripts_dir.exists():
                return set()
            return {f.stem for f in transcripts_dir.glob("*.json")}
    
    def get_summary_episode_ids(self) -> set:
        """Get set of episode IDs that have summaries."""
        if self._anonymous_supabase:
            return set()
        if self.use_supabase:
            return self.db.get_summary_episode_ids(self.user_id)
        else:
            # Local: check filesystem
            summaries_dir = DATA_DIR / "summaries"
            if not summaries_dir.exists():
                return set()
            return {f.stem for f in summaries_dir.glob("*.json") if not f.stem.startswith(".")}
    
    def get_summarized_counts_by_podcast(self) -> Dict[str, int]:
        """Get counts of episodes with summaries for all podcasts."""
        if self._anonymous_supabase:
            return {}
        if self.use_supabase:
            return self.db.get_summarized_counts_by_podcast(self.user_id)
        else:
            # Local: count summaries per podcast
            summary_ids = self.get_summary_episode_ids()
            podcasts = self.db.get_all_podcasts()
            counts: Dict[str, int] = {}
            for p in podcasts:
                episodes = self.db.get_episodes_by_podcast(p.pid)
                count = sum(1 for ep in episodes if ep.eid in summary_ids)
                if count > 0:
                    counts[p.pid] = count
            return counts
    
    def get_truncated_transcripts(self, threshold: float = 0.85) -> List[Dict[str, Any]]:
        """
        Find transcripts that appear to be truncated.
        
        A transcript is considered truncated if its duration is less than
        threshold (default 85%) of the episode's expected duration.
        
        Returns list of dicts with episode_id, episode_title, episode_duration, 
        transcript_duration, and percentage.
        """
        if self.use_supabase:
            return self.db.get_truncated_transcripts(self.user_id, threshold)
        else:
            # Local: check transcript files against episode durations
            truncated = []
            podcasts = self.db.get_all_podcasts()
            transcripts_dir = DATA_DIR / "transcripts"
            
            if not transcripts_dir.exists():
                return []
            
            for p in podcasts:
                episodes = self.db.get_episodes_by_podcast(p.pid)
                for ep in episodes:
                    if ep.duration <= 0:
                        continue
                    
                    transcript_path = storage_path(DATA_DIR, "transcripts", f"{ep.eid}.json")
                    if not transcript_path.exists():
                        continue
                    
                    try:
                        with open(transcript_path, "r", encoding="utf-8") as f:
                            data = json.load(f)
                        transcript_duration = data.get("duration", 0)
                        
                        if transcript_duration <= 0:
                            continue
                        
                        percentage = transcript_duration / ep.duration
                        if percentage < threshold:
                            truncated.append({
                                "episode_id": ep.eid,
                                "pid": ep.pid,
                                "episode_title": ep.title,
                                "episode_duration": ep.duration,
                                "transcript_duration": transcript_duration,
                                "percentage": round(percentage * 100, 1),
                            })
                    except (json.JSONDecodeError, IOError):
                        continue
            
            return truncated


def get_db(user_id: Optional[str] = None) -> DatabaseInterface:
    """
    Get a database interface instance.
    
    Args:
        user_id: Optional user ID for multi-user support (Supabase).
                 If None and USE_SUPABASE is True, operations may fail.
                 If None and USE_SUPABASE is False, uses local SQLite.
    
    Returns:
        DatabaseInterface instance configured for the appropriate backend.
    """
    return DatabaseInterface(user_id)
