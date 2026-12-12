"""CLI-only, isolated YouTube smoke test. No IMVU login, listener, chat or saved media."""
import asyncio
import sys

from bot import Radio, MusicLookupError


async def check(link):
    radio = Radio()
    if not radio.youtube_video_id(link):
        print("Pass one public HTTPS YouTube video URL.")
        return 2
    try:
        # Use the same admission, cooldown and decoder path as a room.
        track = await radio.request_track(link)
        if track.get("wait_seconds"):
            print(f"Verification challenge. Waiting {track['wait_seconds']}s for one retry.", flush=True)
        await radio.start_source(track)
        stop = asyncio.create_task(radio.skip.wait())
        decode = asyncio.create_task(radio.decode_track(track, stop))
        read = asyncio.create_task(radio.pcm.get())
        try:
            done, _ = await asyncio.wait({decode, read}, timeout=55, return_when=asyncio.FIRST_COMPLETED)
            if read in done and len(read.result()) == 17640:
                radio.pcm.task_done()
                print("PASS: YouTube -> FFmpeg -> 100 ms stereo PCM. No broadcast.")
                return 0
            if decode in done:
                decode.result()
            print("No PCM:", radio.last_error or "decoder timeout")
            return 1
        finally:
            radio.interrupt()
            read.cancel()
            await asyncio.gather(decode, stop, read, return_exceptions=True)
    except MusicLookupError as error:
        print("Source unavailable:", error.reason, "retry after", error.retry_after, "seconds")
        return 1
    except Exception as error:
        print("Check failed:", type(error).__name__)
        return 1


if __name__ == "__main__":
    sys.exit(asyncio.run(check(sys.argv[1] if len(sys.argv) == 2 else "")))
