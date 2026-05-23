# 8k — SEC EDGAR 8-K Ingest Service

Streams 8-K filings from SEC EDGAR in near-real time, parses them into
item-level signals, generates an LLM briefing for each, and broadcasts the
result over a WebSocket.

## Layout

```
/
├── services/
│   └── ingest/      the streaming service
│       ├── server.py       FastAPI app + background poll loop (entry point)
│       ├── fetcher.py      EDGAR feed + filing detail fetchers
│       ├── parser.py       builds Filing objects from EDGAR data
│       ├── briefing.py     LLM briefing generation
│       ├── broadcaster.py  WebSocket client registry + fan-out
│       ├── models.py       Filing / Item / Exhibit / Briefing dataclasses
│       ├── seen.py         dedup state (seen.json)
│       └── client.html     direct-feed debug client
├── LICENSE
└── README.md
```

## Run standalone

```bash
cd services/ingest
pip install -r requirements.txt
cp .env.example .env          # set SEC_USER_AGENT and GROQ_API_KEY
uvicorn server:app --host 0.0.0.0 --port 8000
```

- WebSocket feed: `ws://localhost:8000/ws`
- Health check:   `http://localhost:8000/health`
- Debug client:   open `services/ingest/client.html`

## Integration with the Sensybull platform

This service is the upstream source for the **Sensybull** real-time financial
intelligence platform. In that platform it has been integrated into a monorepo
(`sensybull-api`) under `services/ingest/`, where it additionally publishes
every processed filing as a `FilingEvent` to a Redis pub/sub channel
(`filing:new`). The API service subscribes to that channel, persists each
event, and fans it out over authenticated WebSockets to users whose watchlists
match.

The two services share only a documented JSON contract (`events.py` in the
integrated copy) — neither imports the other. This repository remains the
standalone version of the streamer; the Redis publisher and shared event
contract live in the integrated monorepo copy.
