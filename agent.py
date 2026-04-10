import os
import json
import asyncio
import base64
import requests
import typing
import logging
from dotenv import load_dotenv
from livekit import agents
from livekit.agents import Agent, AgentServer, AgentSession, cli, metrics, APIConnectOptions
from livekit.agents.telemetry import set_tracer_provider
from livekit.agents.voice import MetricsCollectedEvent
from livekit.agents.voice.agent_session import SessionConnectOptions
from livekit.plugins import elevenlabs, openai, trugen, silero, deepgram
import openai as _openai_sdk  # moved to module level — avoid re-import per session
 
# OTEL for Langfuse
from opentelemetry.sdk.trace import TracerProvider
from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
from opentelemetry.sdk.trace.export import BatchSpanProcessor
 
import time
import websockets
from livekit.agents import stt
from livekit.agents.utils import AudioBuffer
from livekit.agents.types import NOT_GIVEN, NotGivenOr
from livekit.agents.voice.room_io import RoomOptions
 
load_dotenv()
logger = logging.getLogger("trugen-agent")

# ---------------------------------------------------------------------------
# LOG FILTERING
# ---------------------------------------------------------------------------
class LiveKitNoiseFilter(logging.Filter):
    """
    Suppresses high-frequency, non-actionable LiveKit log messages that would
    otherwise clutter the output every session:

    – silence_padding / input_shorter_by  : VAD internal audio trimming
    – resume_false_interruption           : fires every session when using RecorderIO
                                           (RecorderIO doesn't support pause — expected)
    – audio_stream queue overflow         : single-frame WebRTC buffer drop, harmless
    – inference is slower than realtime   : Silero VAD on CPU, expected on this machine
    """
    _SUPPRESSED = (
        "skipping silence padding",
        "Input is shorter by",
        "resume_false_interruption is enabled but audio output does not support pause",
        "audio stream queue overflow",
        "inference is slower than realtime",
    )

    def filter(self, record: logging.LogRecord) -> bool:
        msg = record.getMessage()
        return not any(phrase in msg for phrase in self._SUPPRESSED)

_noise_filter = LiveKitNoiseFilter()
# Apply to both the agents sub-logger and the base livekit logger (WebRTC messages)
logging.getLogger("livekit.agents").addFilter(_noise_filter)
logging.getLogger("livekit").addFilter(_noise_filter)

 
# ---------------------------------------------------------------------------
# CONFIG RESOLUTION
# ---------------------------------------------------------------------------
EMAIL_BOT_AVATAR_MAP = {
    "amansbot": "0f160301", "jasonbot": "182b03e8", "sameerbot": "05a001fc",
    "mikebot": "be5b2ce0", "johnnybot": "03ae0187", "amanbot": "0f160301",
    "alexbot": "13550375", "amirbot": "18c4043e", "akbarsbot": "48d778c9",
    "akbarbot": "48d778c9", "jessicabot": "1a640442", "lisasbot": "1a640442",
    "lisabot": "1a640442", "cathybot": "1a640442", "sofiabot": "1a640442",
    "lucybot": "1a640442", "kiarabot": "1a640442", "jenniferbot": "1a640442",
    "priyabot": "1a640442", "chloebot": "1a640442", "mishabot": "1a640442",
    "alliebot": "1a640442"
}
 
MALE_AVATAR_IDS = {
    "182b03e8", "05a001fc", "be5b2ce0", "03ae0187",
    "1fa504ff", "0f160301", "13550375", "48d778c9", "18c4043e"
}
 
DEFAULT_AVATAR_ID = "1a640442"
 
# ---------------------------------------------------------------------------
# RECALL.AI STT — connects to relay with room_id in URL
# ---------------------------------------------------------------------------
class RecallAIDirectSTT(stt.STT):
    def __init__(self, ctx: agents.JobContext, recall_bot_id: str = "", room_id: str = ""):
        super().__init__(capabilities=stt.STTCapabilities(streaming=True, interim_results=True))
        self._ctx = ctx
        self._recall_bot_id = recall_bot_id
        self._room_id = room_id  # ← LiveKit room name, used in relay URL
 
    @property
    def provider(self) -> str: return "recall-ai-direct"
 
    async def _recognize_impl(self, buffer: AudioBuffer, *, language: NotGivenOr[str] = NOT_GIVEN, conn_options: APIConnectOptions = APIConnectOptions()) -> stt.SpeechEvent:
        return stt.SpeechEvent(type=stt.SpeechEventType.START_OF_SPEECH, alternatives=[])
 
    def stream(self, *, language: NotGivenOr[str] = NOT_GIVEN, conn_options: APIConnectOptions = APIConnectOptions()) -> "RecallSpeechStream":
        logger.info(f"[STT] Creating new RecallSpeechStream... bot_id={self._recall_bot_id}")
        return RecallSpeechStream(
            stt=self,
            conn_options=conn_options,
            ctx=self._ctx,
            recall_bot_id=self._recall_bot_id,
            room_id=self._room_id,
        )
 
 
class RecallSpeechStream(stt.SpeechStream):
    def __init__(self, *, stt: RecallAIDirectSTT, conn_options: APIConnectOptions,
                 ctx: agents.JobContext, recall_bot_id: str = "", room_id: str = "") -> None:
        super().__init__(stt=stt, conn_options=conn_options)
        self._ctx = ctx
        self._recall_bot_id = recall_bot_id
        self._room_id = room_id
        self._speaking = False
 
    def _emit_final(self, text: str):
        if not text: return
        if not self._speaking:
            self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.START_OF_SPEECH, alternatives=[]))
            self._speaking = True
        self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.END_OF_SPEECH, alternatives=[stt.SpeechData(text=text, language="en")]))  # type: ignore
        self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.FINAL_TRANSCRIPT, alternatives=[stt.SpeechData(text=text, language="en")]))  # type: ignore
        self._speaking = False
 
    def _emit_interim(self, text: str):
        if not text: return
        if not self._speaking:
            self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.START_OF_SPEECH, alternatives=[]))
            self._speaking = True
        self._event_ch.send_nowait(stt.SpeechEvent(type=stt.SpeechEventType.INTERIM_TRANSCRIPT, alternatives=[stt.SpeechData(text=text, language="en")]))  # type: ignore
 
    async def _run(self) -> None:
        base_url = os.getenv("EXTERNAL_MEETINGS_WS_URL", "").strip()
        if not base_url:
            logger.warning("[RECALL] EXTERNAL_MEETINGS_WS_URL is not set!")
        retry_delay = 2
 
        # -----------------------------------------------------------------------
        # RELAY ROUTING: Include room_id (and bot_id) as query params so the relay
        # can match this agent WS connection to incoming Recall.ai events.
        # Recall.ai connects to the relay with ?room_id=... in its endpoint URL;
        # the relay routes by matching the same param on the agent side.
        # We also send message-based registration as a secondary/fallback protocol.
        # -----------------------------------------------------------------------
        room_id = self._room_id or self._ctx.room.name
        logger.info(f"[RECALL] Base URL: {base_url}")
 
        while True:
            try:
                logger.info(f"[RECALL] Initializing WebSocket connection to {base_url}...")
                async with websockets.connect(
                    base_url,
                    ping_interval=20,
                    ping_timeout=20,
                    open_timeout=15,
                ) as ws:
                    logger.info("[RECALL] Handshake successful. Sending registration messages...")
                    
                    # 1. Register Room ID
                    reg_room = {"type": "set_lk_room_id", "data": room_id}
                    logger.info(f"[RECALL] Sending Room Registration \u2192 {reg_room}")
                    await ws.send(json.dumps(reg_room))
                    
                    # 2. Register Bot ID (optional)
                    if self._recall_bot_id:
                        reg_bot = {"type": "set_bot_id", "data": self._recall_bot_id}
                        logger.info(f"[RECALL] Sending Bot Registration \u2192 {reg_bot}")
                        await ws.send(json.dumps(reg_bot))
                    else:
                        logger.warning("[RECALL] No bot_id provided for registration. Routing might depend solely on room_id.")
 
                    logger.info(f"[RECALL] \u2713 Handshake and registration successful. Room: {room_id}")
                    retry_delay = 2
 
                    while True:
                        try:
                            raw = await asyncio.wait_for(ws.recv(), timeout=30.0)
                        except asyncio.TimeoutError:
                            logger.debug("[RECALL] keepalive ping")
                            await ws.ping()
                            continue
 
                        msg = json.loads(raw)
                        event = msg.get("event")
                        logger.debug(f"[RECALL] Incoming event: {event} | Payload: {raw}")

                        if event in ("transcript.data", "transcript.partial_data"):
                            # Robust parsing: try nested 'data.data' then fall back to 'data'
                            inner_data = msg.get("data", {})
                            if isinstance(inner_data, dict) and "data" in inner_data:
                                inner_data = inner_data.get("data", {})
                            
                            words = inner_data.get("words", []) if isinstance(inner_data, dict) else []
                            text = " ".join(
                                w.get("text", "") for w in words
                                if isinstance(w, dict) and w.get("text")
                            ).strip()

                            if text:
                                if event == "transcript.data":
                                    participant = inner_data.get("participant", {})
                                    speaker = participant.get("name", "Unknown") if isinstance(participant, dict) else "Unknown"
                                    logger.debug(f"[RECALL] FINAL | {speaker}: {text}")
                                    self._emit_final(f"{speaker}: {text}")
                                else:
                                    logger.debug(f"[RECALL] PARTIAL: {text}")
                                    self._emit_interim(text)
 
                        elif event == "participant_events.join":
                            participant = msg.get("data", {}).get("data", {}).get("participant", {})
                            name = participant.get("name", "Unknown") if isinstance(participant, dict) else "Unknown"
                            logger.info(f"[RECALL] ✓ Participant joined: {name}")
 
                        elif event == "participant_events.leave":
                            participant = msg.get("data", {}).get("data", {}).get("participant", {})
                            name = participant.get("name", "Unknown") if isinstance(participant, dict) else "Unknown"
                            logger.info(f"[RECALL] Participant left: {name}")
 
                        else:
                            # Log ANY unrecognised event so we can debug relay message format
                            logger.info(f"[RECALL] Unknown event type: {event} | raw: {raw[:200]}")
 
            except websockets.InvalidHandshake as e:
                logger.error(f"[RECALL] \u2717 Protocol error during handshake: {e}. Check if the URL is a valid WS/WSS endpoint. Retrying...")
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30)
            except websockets.ConnectionClosed as e:
                logger.warning(f"[RECALL] ! Connection closed unexpectedly: {e} (code={e.code}). Attempting reconnect in {retry_delay}s...")
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30)
            except Exception as e:
                logger.error(f"[RECALL] \u2717 Unexpected error in relay loop: {e}. Full context follows:", exc_info=True)
                await asyncio.sleep(retry_delay)
                retry_delay = min(retry_delay * 2, 30)
 
  
def resolve_config(ctx: agents.JobContext) -> tuple[dict, str]:
    # 1. Job Metadata (Highest Priority for Dispatches)
    try:
        if ctx.job and ctx.job.metadata:
            cfg = json.loads(ctx.job.metadata)
            if cfg.get("recallBotId"):
                return cfg, "recall"
            if cfg.get("openclawUrl"):
                return cfg, "email_dispatch"
    except Exception as e:
        logger.debug(f"[CONFIG] Failed to parse job metadata: {e}")

    # 2. Room Metadata
    try:
        if ctx.room.metadata:
            cfg = json.loads(ctx.room.metadata)
            if cfg.get("recallBotId"):
                 return cfg, "recall"
            if cfg.get("openclawUrl"):
                return cfg, "room_metadata"
    except Exception as e:
        logger.debug(f"[CONFIG] Failed to parse room metadata: {e}")

    # 3. Participant Metadata
    for p in ctx.room.remote_participants.values():
        try:
            if p.metadata:
                cfg = json.loads(p.metadata)
                if cfg.get("openclawUrl"):
                    type = "url_share" if str(cfg.get("sessionKey", "")).startswith("session-") else "website"
                    if cfg.get("recallBotId"): type = "recall"
                    return cfg, type
        except: pass

    # 4. Backend Dynamic Lookup (by Room Name/Email)
    room_id = ctx.room.name
    if room_id and not room_id.startswith("room-"):
        email = room_id if "@" in room_id else f"{room_id}@agent.truhire.ai"
        try:
            base_url = os.getenv("FRONTEND_URL", "").rstrip("/")
            if base_url:
                logger.info(f"[CONFIG] Fetching sync config for {email}...")
                resp = requests.get(f"{base_url}/api/agents/config?email={email}", timeout=5)
                if resp.status_code == 200:
                    cfg = resp.json()
                    if cfg.get("openclawUrl"):
                        mode = "recall" if cfg.get("recallBotId") else "email_dispatch"
                        return cfg, mode
        except Exception as e:
            logger.debug(f"[CONFIG] Lookup error for {email}: {e}")

    return {}, "unknown"
 
 
def setup_langfuse(metadata: dict):
    pub = os.getenv("LANGFUSE_PUBLIC_KEY")
    sec = os.getenv("LANGFUSE_SECRET_KEY")
    host = os.getenv("LANGFUSE_HOST") or os.getenv("LANGFUSE_BASE_URL")
 
    if not all([pub, sec, host]):
        print("[LANGFUSE] Missing credentials, tracing disabled.")
        return None
 
    auth = base64.b64encode(f"{pub}:{sec}".encode()).decode()
    safe_host = str(host).rstrip("/")
    os.environ["OTEL_EXPORTER_OTLP_ENDPOINT"] = f"{safe_host}/api/public/otel"
    os.environ["OTEL_EXPORTER_OTLP_HEADERS"] = f"Authorization=Basic {auth}"
 
    tp = TracerProvider()
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter()))
    set_tracer_provider(tp, metadata=metadata)
    return tp
 
 
# ---------------------------------------------------------------------------
# AGENT
# ---------------------------------------------------------------------------
class MyAgent(Agent):
    def __init__(self) -> None:
        super().__init__(instructions=(
            "You are a helpful AI assistant. "
            "IMPORTANT: Keep EVERY response to 1-2 short spoken sentences maximum (under 30 words). "
            "Be direct, warm, and conversational. "
            "Never use markdown, bullet points, lists, or any formatting. "
            "If a question needs a longer answer, give the most important part first and offer to elaborate."
        ))
 
# ---------------------------------------------------------------------------
# MODULE-LEVEL SINGLETONS  (loaded once at startup, reused across all sessions)
# ---------------------------------------------------------------------------
# Silero VAD is cached so it's not re-loaded from disk on every new connection.
_VAD_SINGLETON: silero.VAD | None = None

def get_vad() -> silero.VAD:
    global _VAD_SINGLETON
    if _VAD_SINGLETON is None:
        _VAD_SINGLETON = silero.VAD.load()
    return _VAD_SINGLETON

async def warmup_llm(llm: openai.LLM, session_key: str) -> None:
    """
    Send a lightweight warmup request to the LLM backend to trigger cold-start
    initialization (model loading, GPU warmup, connection pool setup).
    This runs in parallel with avatar readiness polling to hide latency.
    """
    try:
        logger.info("[LLM] Sending warmup request to backend...")
        # Access the underlying OpenAI client from the LLM instance
        # The _client is the _openai_sdk.AsyncOpenAI we passed during LLM creation
        client = getattr(llm, '_client', None)
        if client is None:
            logger.warning("[LLM] Could not access underlying client, skipping warmup")
            return

        # Send a minimal chat completion request to warm up the backend
        await client.chat.completions.create(
            model="openclaw",
            messages=[{"role": "user", "content": "."}],
            max_tokens=1,  # minimal response
            stream=False,  # non-streaming for simplicity
        )
        logger.info("[LLM] Warmup complete - backend ready")
    except Exception as e:
        # Non-fatal: even if warmup fails, the real request will retry
        logger.warning(f"[LLM] Warmup failed (non-fatal): {e}")

async def warmup_tts(tts: elevenlabs.TTS) -> None:
    """
    Send a lightweight warmup request to ElevenLabs TTS to establish WebSocket
    connection, auth, and any internal initialization before first real request.
    """
    try:
        logger.info("[TTS] Sending warmup request to ElevenLabs...")
        # Use the synthesize method with empty/silent text to warm up connection
        # This establishes the WebSocket and auth without generating audible audio
        stream = tts.synthesize("hi")  # Shortest possible text
        # Consume the stream to trigger connection setup
        async for _ in stream:
            break  # We only need to trigger the connection
        logger.info("[TTS] Warmup complete - ElevenLabs ready")
    except Exception as e:
        # Non-fatal: even if warmup fails, the real request will work
        logger.warning(f"[TTS] Warmup failed (non-fatal): {e}")

# num_idle_processes=1: keeps one pre-warmed Python worker process alive so
# there's no cold-start delay when a user connects. Without it, every connection
# shows "no warmed process available" and waits ~1-2s for process init.
# NOTE: load_fnc is deliberately omitted — it must return a float and adding
# it caused a crash (NoneType + float). The get_vad() singleton handles
# VAD caching without any prewarm hook.
server = AgentServer(num_idle_processes=1)
 
@server.rtc_session(agent_name="clawdface")
async def my_agent(ctx: agents.JobContext):
    await ctx.connect()
 
    config, connection_type = {}, "unknown"
    for _ in range(30):
        config, connection_type = resolve_config(ctx)
        if config: break
        await asyncio.sleep(0.5)

    logger.info(f"[METADATA] Resolution Completed | Mode: {connection_type.upper()}")
    logger.info(f"[METADATA] Room Metadata: {ctx.room.metadata[:300]}")
    logger.info(f"[METADATA] Job Metadata: {ctx.job.metadata[:300]}")

    if not config:
        logger.error(f"[SESSION] \u2717 Failed to resolve config for room {ctx.room.name}")
        return

    url = config.get("openclawUrl", "").strip()
    token = config.get("gatewayToken", "")
    key = config.get("sessionKey", "")
    avatar_id = config.get("avatarId") or os.getenv("TRUGEN_AVATAR_ID") or DEFAULT_AVATAR_ID
    voice_id = "CwhRBWXzGAHq8TQ4Fs17" if avatar_id in MALE_AVATAR_IDS else "FGY2WhTYpPnrIDTdsKH5"

    tp = setup_langfuse({
        "langfuse.session.id": ctx.room.name,
        "langfuse.user.id": key,
        "langfuse.tags": json.dumps(["production", f"source:{connection_type}", f"avatar:{avatar_id}"]),
        "connection.type": connection_type,
        "avatar.id": avatar_id,
        "room.name": ctx.room.name
    })

    if tp:
        async def _flush_sync() -> None:
            tp.force_flush()
        ctx.add_shutdown_callback(_flush_sync)

    llm = openai.LLM(
        model="openclaw",
        client=_openai_sdk.AsyncOpenAI(
            base_url=f"{url}/v1",
            api_key=token,
            default_headers={
                "x-openclaw-session-key": key,
                "x-openclaw-agent-id": "main",
                "ngrok-skip-browser-warning": "true"
            },
            # timeout=None was a production risk — a hung HTTP connection would
            # silently freeze the session indefinitely with no error or recovery.
            # 90s covers the worst-case avatar synthesis latency with headroom.
            timeout=_openai_sdk.Timeout(connect=10.0, read=90.0, write=30.0, pool=5.0),
            max_retries=1  # one retry for transient network errors
        )
    )

    # Create TTS instance separately so we can warm it up
    tts_provider = elevenlabs.TTS(voice_id=voice_id, model="eleven_flash_v2_5")

    # Start LLM and TTS warmup in parallel — triggers backend cold-start 
    # (model loading, GPU warmup, connection pool setup) while we continue 
    # with avatar setup. This hides the latency in the ~6-9s avatar poll.
    warmup_llm_task = asyncio.create_task(warmup_llm(llm, key))
    warmup_tts_task = asyncio.create_task(warmup_tts(tts_provider))

    vad_provider = get_vad()  # uses pre-warmed singleton, no disk I/O
    if connection_type in ("email_dispatch", "recall") or config.get("recallBotId"):
        recall_bot_id = config.get("recallBotId", "") or ""
        livekit_room_id = config.get("roomId") or ctx.room.name
        logger.info(f"[SESSION] Start: {connection_type} | Mode: RECALL | Bot: {recall_bot_id or 'none'}")
        logger.info(f"[STT] Meeting mode RecallAIDirectSTT | room_sid={livekit_room_id}")
        stt_provider = RecallAIDirectSTT(ctx=ctx, recall_bot_id=recall_bot_id, room_id=livekit_room_id)
    else:
        logger.info(f"[SESSION] Start: {connection_type} | Mode: STANDARD")
        logger.info(f"[STT] Standard mode \u2192 Deepgram STTv2 (Flux)")
        stt_provider = deepgram.STTv2(
            model="flux-general-en",
            # 0.3 (down from 0.4): slightly more aggressive end-of-turn detection.
            # Saves ~300ms per response without meaningfully cutting users off mid-thought.
            eager_eot_threshold=0.3,
        )

    session = AgentSession(
        stt=stt_provider,
        vad=vad_provider,
        llm=llm,
        tts=tts_provider,
        conn_options=SessionConnectOptions(
            llm_conn_options=APIConnectOptions(
                timeout=90.0,   # matches the OpenAI client read timeout
                max_retry=1     # one retry on session-level LLM connection errors
            )
        )
    )

    # Track first user message for thinking phrase (fills silence while LLM processes)
    first_message_received = False

    @session.on("user_input_transcribed")
    def on_user_speech(ev: agents.UserInputTranscribedEvent):
        nonlocal first_message_received
        logger.info(f"[DEBUG] Transcription event: transcript='{ev.transcript}', is_final={ev.is_final}, first_message={first_message_received}")
        if ev.transcript and ev.is_final:
            logger.info(f"[STT] {ev.transcript}")
            if not first_message_received:
                first_message_received = True
                logger.info("[SESSION] First message received - playing thinking phrase")
                try:
                    # Play thinking phrase immediately with interruptions disabled
                    # This ensures it plays before the LLM response starts
                    session.say("Give me a few seconds, I'm waking up OpenClaw.", allow_interruptions=False)
                    logger.info("[SESSION] Thinking phrase queued successfully")
                except Exception as e:
                    logger.error(f"[SESSION] Failed to play thinking phrase: {e}")

    @session.on("conversation_item_added")
    def on_item_added(ev: agents.ConversationItemAddedEvent):
        if getattr(ev.item, "role", None) == "assistant":
            content = getattr(ev.item, "content", None)
            if content: logger.info(f"[TTS] Avatar: {content}")


    if connection_type in ("email_dispatch", "recall") or config.get("recallBotId"):
        room_opts = RoomOptions(close_on_disconnect=False)
        logger.info("[SESSION] Meeting mode active: close_on_disconnect=False")
    else:
        room_opts = NOT_GIVEN

    try:
        trugen_avatar = trugen.AvatarSession(avatar_id=avatar_id)
        await trugen_avatar.start(session, room=ctx.room)
        await session.start(MyAgent(), room=ctx.room, room_options=room_opts)

        # ── Avatar-Gated Greeting ────────────────────────────────────────────────
        # IMPORTANT: session.say() must NOT be called until the trugen-avatar
        # participant has published its audio/video tracks. Calling it before
        # the avatar is ready causes TTS audio to be sent into an uninitialized
        # pipeline — the "playback_finished" acknowledgement never arrives and
        # ALL user responses are silently blocked for 60 seconds.
        #
        # We poll until the avatar publishes tracks (typically 6-9 seconds), then
        # send the greeting. The frontend stays on the "loading" screen the whole
        # time, so users never see a confusing silent period.
        # ────────────────────────────────────────────────────────────────────────
        avatar_ready = False
        for _attempt in range(50):          # poll up to 25 seconds (50 × 0.5s)
            for p in ctx.room.remote_participants.values():
                if p.identity == "trugen-avatar" and p.track_publications:
                    avatar_ready = True
                    break
            if avatar_ready:
                logger.info(f"[SESSION] Avatar ready after {_attempt * 0.5:.1f}s — sending greeting")
                break
            await asyncio.sleep(0.5)

        if not avatar_ready:
            logger.warning("[SESSION] Avatar readiness timeout (25s) — sending greeting anyway")

        # Ensure LLM and TTS warmups completed (non-blocking if already done)
        # This guarantees the backends are ready before first real user interaction
        try:
            await asyncio.wait_for(warmup_llm_task, timeout=2.0)
        except asyncio.TimeoutError:
            logger.warning("[LLM] Warmup still in progress, proceeding anyway")
        
        try:
            await asyncio.wait_for(warmup_tts_task, timeout=3.0)
        except asyncio.TimeoutError:
            logger.warning("[TTS] Warmup still in progress, proceeding anyway")

        # Small stabilization pause so the audio I/O pipeline is fully wired
        await asyncio.sleep(0.5)
        session.say("Hello! Let's get started.")
        logger.info("[SESSION] Greeting sent — agent ready")

    except Exception as e:
        logger.error(f"[SESSION] ✗ Fatal error: {e}")
        raise


if __name__ == "__main__":
    import sys
    if len(sys.argv) > 1 and sys.argv[1] == "download-files":
        silero.VAD.load()
        sys.exit(0)

    cli.run_app(server)