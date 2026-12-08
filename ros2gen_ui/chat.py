"""Claude chat panel.

Nothing is sent to Anthropic until the user sends a chat message. Each message
carries a fresh snapshot of the ROS graph and workspace (the same text the UI
shows under "What Claude sees"). Conversations live in memory only.
"""
from __future__ import annotations

import json
import threading
import time
import uuid

SYSTEM = """You are the assistant inside ros2gen dashboard, a local web UI for a running ROS 2 system.
The user is a robotics developer. Each user turn starts with a <ros_context> block: a snapshot of the
live ROS graph (nodes, topics with rates, services, actions), processes started from the dashboard with
their recent log lines, thread-tracking results (executor, callback timings, warnings) and the
recording state. Use it to answer concretely: name the actual nodes, topics and numbers you see.

Guidelines:
- Be practical and brief. Give the exact ROS 2 code, launch or parameter change when it helps
  (rclcpp or rclpy, Humble/Jazzy APIs).
- Thread questions: explain executors (SingleThreaded vs MultiThreaded), callback groups
  (MutuallyExclusive vs Reentrant) and what the timings show. Callback-group findings in the context
  are inferred from what overlapped; say so when it matters.
- If the context lacks something you need, say what to open or run in the dashboard.
- The user sometimes writes in romanized Telugu; reply in the same language and style they use.
"""


def _trim(obj, n=12):
    if isinstance(obj, list):
        return obj[:n] + ([f"... {len(obj) - n} more"] if len(obj) > n else [])
    return obj


def build_context(app, focus: dict | None = None) -> str:
    """A compact text snapshot of what the dashboard sees right now."""
    g = app.backend.graph()
    lines = [f"backend: {g.get('backend')}  ROS_DISTRO: {g.get('distro')}  time: {time.strftime('%H:%M:%S')}"]
    nodes = [n for n in g["nodes"] if not n.get("hidden")]
    lines.append(f"\nNODES ({len(nodes)}):")
    for n in nodes[:60]:
        lc = " [lifecycle]" if n.get("lifecycle") else ""
        pubs = ", ".join(p["name"] for p in n["pubs"] if p["name"] not in ("/rosout", "/parameter_events"))
        subs = ", ".join(p["name"] for p in n["subs"] if p["name"] != "/parameter_events")
        srvs = [s["name"] for s in n["services"] if not s["name"].rsplit("/", 1)[-1].endswith(
            ("_parameters", "_parameter_types", "describe_parameters", "set_parameters_atomically"))]
        lines.append(f"- {n['name']}{lc}\n    pub: {pubs or '-'}\n    sub: {subs or '-'}"
                     f"\n    services: {', '.join(_trim(srvs, 8)) or '-'}")
    topics = [t for t in g["topics"] if not t.get("hidden") and not t.get("internal")]
    lines.append(f"\nTOPICS ({len(topics)}):  name | type | Hz | bytes/s | pubs -> subs")
    for t in topics[:120]:
        hz = "?" if t.get("hz") is None else t["hz"]
        lines.append(f"- {t['name']} | {', '.join(t['types'])} | {hz} | {t.get('bw') or 0} | "
                     f"{','.join(t['pubs']) or '-'} -> {','.join(t['subs']) or '-'}")
    if g.get("actions"):
        lines.append("\nACTIONS:")
        for a in g["actions"][:40]:
            lines.append(f"- {a['name']} ({', '.join(a['types'])}) servers={a['servers']} clients={a['clients']}")
    procs = app.procs.list()
    if procs:
        lines.append("\nPROCESSES STARTED FROM DASHBOARD:")
        for p in procs:
            lines.append(f"- {p['label']} pid={p['pid']} running={p['running']} rc={p['returncode']} nodes={p['nodes']}")
            m = app.procs.procs.get(p["key"])
            if m and m.log:
                tail = list(m.log)[-15:]
                lines.append("    last log lines:\n" + "\n".join("      " + x[:200] for x in tail))
    tr = app.trace.analysis
    if tr:
        lines.append(f"\nTHREAD TRACKING (ros2_tracing, {tr['duration_s']} s, {tr['events']} events):")
        for p in tr["processes"]:
            lines.append(f"- pid {p['pid']} {p['procname']}: nodes={p['nodes']} executor={p['executor']} "
                         f"thread busy %={p['thread_busy']}")
            for gr in p["groups"]:
                lines.append(f"    {gr['node']}: callback groups (inferred): {gr['groups']}")
        lines.append("  callbacks: node | kind | name | count | mean us | p95 us | max us | Hz | threads")
        for c in sorted(tr["callbacks"], key=lambda c: -c["total_ms"])[:40]:
            lines.append(f"  - {c['node']} | {c['kind']} | {c['name']} | {c['count']} | {c['mean_us']} | "
                         f"{c['p95_us']} | {c['max_us']} | {c['hz']} | {c['threads']}")
        for w in tr["warnings"][:20]:
            lines.append(f"  WARNING: {w['text']}")
    rec = app.recorder.status()
    if rec["recording"]:
        lines.append(f"\nRECORDING: {rec['folder']} paused={rec['paused']} topics={rec['topics']}")
    if focus:
        lines.append(f"\nUSER IS LOOKING AT: {json.dumps(focus)[:500]}")
        if focus.get("pid"):
            try:
                snap = app.samplers.get(int(focus["pid"])).snapshot()
                lines.append("thread states (from /proc sampling, last 10 s): " + "; ".join(
                    f"tid {t['tid']} '{t['name']}' cpu {t['cpu']}% running {t['running_pct']}% "
                    f"blocked-io {t['blocked_pct']}%" for t in snap["threads"][:30]))
            except Exception:
                pass
    if app.workspace:
        lines.append(f"\nWORKSPACE: {app.workspace}")
        lines.append("launchable: " + ", ".join(f"{i['package']}/{i['name']}" for i in app.launchables()[:60]))
    return "\n".join(lines)


class ChatManager:
    def __init__(self, cfg_loader):
        self.cfg_loader = cfg_loader
        self.convs: dict[str, list] = {}
        self.lock = threading.Lock()

    def _client(self):
        import anthropic
        key = self.cfg_loader().get("anthropic_api_key")
        return anthropic.Anthropic(api_key=key) if key else anthropic.Anthropic()

    def new(self) -> str:
        cid = uuid.uuid4().hex[:12]
        with self.lock:
            self.convs[cid] = []
        return cid

    def stream(self, cid: str, text: str, context: str):
        """Yield ('text', str) chunks, then ('done', info) or ('error', msg)."""
        try:
            import anthropic
        except ImportError:
            yield "error", "The anthropic package is missing: pip install 'ros2gen[ui]'"
            return
        cfg = self.cfg_loader()
        with self.lock:
            history = self.convs.setdefault(cid, [])
            msgs = list(history)
        user_msg = {"role": "user", "content": f"<ros_context>\n{context}\n</ros_context>\n\n{text}"}
        msgs.append(user_msg)
        try:
            client = self._client()
        except Exception as e:
            yield "error", f"No Anthropic credentials: {e}. Add your API key in Settings."
            return
        params = dict(model=cfg.get("model") or "claude-opus-5-5", max_tokens=32000, system=SYSTEM,
                      messages=msgs, thinking={"type": "adaptive"},
                      output_config={"effort": cfg.get("effort") or "medium"})
        try:
            try:
                # server-side fallback: if the model declines, the API retries on a fallback model
                ctx = client.beta.messages.stream(betas=["server-side-fallback-2026-07-01"],
                                                  fallbacks="default", **params)
                final = yield from self._run(ctx)
            except anthropic.BadRequestError as e:
                if "fallback" not in str(e).lower():
                    raise
                final = yield from self._run(client.messages.stream(**params))
        except anthropic.AuthenticationError:
            yield "error", "Anthropic rejected the API key. Check it in Settings."
            return
        except anthropic.RateLimitError:
            yield "error", "Rate limited by the Anthropic API. Try again in a minute."
            return
        except anthropic.APIConnectionError:
            yield "error", "Could not reach the Anthropic API (network)."
            return
        except anthropic.APIStatusError as e:
            yield "error", f"Anthropic API error {e.status_code}: {e.message}"
            return
        except TypeError as e:
            if "authentication" in str(e).lower():
                yield "error", "No Anthropic API key yet. Add it in Settings (or set ANTHROPIC_API_KEY)."
            else:
                yield "error", f"Chat failed: {e}"
            return
        except Exception as e:  # never break the event stream
            yield "error", f"Chat failed: {type(e).__name__}: {e}"
            return
        if final is None:
            return
        if final.stop_reason == "refusal":
            yield "error", "Claude declined to answer this one."
        with self.lock:
            # keep the full assistant content (thinking blocks included) so history stays valid
            self.convs[cid] = msgs + [{"role": "assistant",
                                       "content": [b.to_dict() for b in final.content]}]
        yield "done", {"stop_reason": final.stop_reason, "model": final.model,
                       "input_tokens": final.usage.input_tokens, "output_tokens": final.usage.output_tokens}

    @staticmethod
    def _run(ctx):
        with ctx as stream:
            for chunk in stream.text_stream:
                yield "text", chunk
            return stream.get_final_message()
