"""File-backed CAPTCHA handoff.

The answer arrives in the Telegram text handler while the automation thread is
blocked in a browser call. A file is the handoff, not a flag: it survives a
restart and the sweeper can expire it.

Two access styles, deliberately:
  * pending_for / submit_answer  — uid-scoped, for the cookie flow, where any
    user may answer while others also have jobs open.
  * wait_for_answer              — global, for the ACSR flow, which parks one
    worker thread waiting on one user.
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
    except (OSError, json.JSONDecodeError):
        return {}
    return data if isinstance(data, dict) else {}


def _write(data):
    path = _path()
    os.makedirs(os.path.dirname(path) or ".", exist_ok=True)
    tmp = path + ".tmp"
    with open(tmp, "w", encoding="utf-8") as fh:
        json.dump(data, fh)
    os.replace(tmp, path)


def pending_for(uid):
    """The open request for this uid, or None if absent/answered/expired."""
    entry = _read().get(str(uid))
    if not entry or entry.get("answered_at"):
        return None
    if time.time() > float(entry.get("deadline", 0)):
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
    print(f"[captcha] awaiting answer for {uid} ({timeout}s)")


def submit_answer(uid, text):
    """Claim the pending request for uid. Returns a dict or None.

    Claiming removes the entry, so a stray second message cannot re-trigger the
    flow. A rejected answer re-opens via open_request, which is a new claim.
    """
    entry = pending_for(uid)
    if entry is None:
        return None
    answer = (text or "").strip()
    if not answer:
        return None
    data = _read()
    data.pop(str(uid), None)
    _write(data)
    print(f"[captcha] answer claimed for {uid}")
    return {"uid": int(uid), "answer": answer, "chat_id": entry.get("chat_id")}


def wait_for_answer(timeout=DEFAULT_TIMEOUT, poll=3):
    """Block until any answer lands or the window closes loose.

    For the ACSR flow only. Returns the claimed entry dict.
    """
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


def clear_all():
    try:
        os.remove(_path())
    except OSError:
        pass
