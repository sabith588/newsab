"""File-backed CAPTCHA handoff.

The answer arrives in the Telegram text handler while the automation thread is
blocked in a browser call. A file is the handoff, not a flag: it survives a
restart and the sweeper can expire it.

Two access styles, deliberately:
  * pending_for / pending_all / submit_answer — uid-scoped, for the cookie and
    ACSR flows, where several users may have jobs open at once.
  * wait_for_answer                            — global, for legacy callers that
    park one worker thread waiting on one user.

Every miss is logged. Silence is the worst failure mode this module can have.
"""

import json
import os
import time

DEFAULT_TIMEOUT = 240


def _path():
    return os.environ.get("CAPTCHA_PENDING_PATH") or os.path.join(
        os.environ.get("DATA_DIR") or "data", "captcha_pending.json"
    )


def _read():
    try:
        with open(_path(), "r", encoding="utf-8") as fh:
            data = json.load(fh)
    except FileNotFoundError:
        return {}
    except (OSError, json.JSONDecodeError) as exc:
        print(f"[captcha][warn] unreadable pending file {_path()}: {exc}")
        return {}
    return data if isinstance(data, dict) else {}


def _write(data):
    path = _path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh, indent=2)
        fh.flush()
        os.fsync(fh.fileno())
    os.replace(tmp, path)


def pending_for(uid):
    """The open request for this uid, or None if absent/answered/expired."""
    data = _read()
    entry = data.get(str(uid))
    if not entry:
        print(f"[captcha] miss uid={uid} (no slot; have={list(data)})")
        return None
    if entry.get("answered_at"):
        print(f"[captcha] miss uid={uid} (already answered)")
        return None
    left = float(entry.get("deadline", 0)) - time.time()
    if left <= 0:
        print(f"[captcha] miss uid={uid} (expired {-left:.0f}s ago)")
        return None
    return entry


def pending_all():
    """Every open, unanswered, unexpired request. uid -> entry."""
    stamp = time.time()
    return {
        uid: entry
        for uid, entry in _read().items()
        if not entry.get("answered_at") and stamp <= float(entry.get("deadline", 0))
    }


def open_request(uid, chat_id=None, timeout=DEFAULT_TIMEOUT):
    """Register a pending CAPTCHA for uid. Call BEFORE sending the photo."""
    data = _read()
    now = time.time()
    data[str(uid)] = {
        "chat_id": chat_id,
        "opened_at": now,
        "deadline": now + float(timeout),
        "answer": None,
        "answered_at": None,
    }
    _write(data)
    print(f"[captcha] opened uid={uid} chat={chat_id} ({timeout}s) -> {_path()}")


def submit_answer(uid, text, chat_id=None):
    """Claim the pending request for uid. Returns a dict or None.

    chat_id is accepted but not enforced: the photo may be delivered to a
    captcha channel while the reply is typed anywhere, and a uid match alone
    is unambiguous because one user has one job at a time.

    Claiming removes the entry, so a stray second message cannot re-trigger the
    flow. A rejected answer re-opens via open_request, which is a new claim.
    """
    entry = pending_for(uid)
    if entry is None:
        return None
    answer = (text or "").strip()
    if not answer:
        print(f"[captcha] miss uid={uid} (empty answer)")
        return None
    data = _read()
    data.pop(str(uid), None)
    _write(data)
    print(f"[captcha] claimed uid={uid} answer={answer!r} (from chat={chat_id}, opened in chat={entry.get('chat_id')})")
    return {"uid": int(uid), "answer": answer, "chat_id": entry.get("chat_id")}


def wait_for_answer(timeout=DEFAULT_TIMEOUT, poll=3):
    """Block until any answer lands or the window closes loose. Legacy/ACSR."""
    deadline = time.time() + timeout
    while time.time() < deadline:
        data = _read()
        for uid, entry in list(data.items()):
            if entry.get("answered_at"):
                data.pop(uid, None)
                _write(data)
                return entry
        time.sleep(poll)
    raise TimeoutError(f"no captcha answer within {timeout}s")


def clear(uid):
    data = _read()
    if data.pop(str(uid), None) is not None:
        _write(data)
        print(f"[captcha] cleared uid={uid}")


def clear_all():
    try:
        os.remove(_path())
        print("[captcha] cleared all")
    except OSError:
        pass
