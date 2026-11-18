"""
Mailbox for the CZN server: mail/get_mail_list, get_mail_exist, receive_mails, read_mails,
bookmark_mail and delete_mails.

A mail as the server lists it (captured):
  {"id": "543611258", "res_id": "mail_coupon_reward", "items": {"2000004": 500}, "duration": 2592000,
   "status": 0, "bookmark": 0, "createAt": ..., "updateAt": ..., "receivedAt": 0, ...}
status 0 = new, 1 = read, 2 = received. Mail ids travel as numbers in requests and as strings in
replies. The list is newest first; get_mail_exist is true while a mail with items is not received.
"""

import time

NEW, READ, RECEIVED = 0, 1, 2


def _ids(params: dict) -> set:
    return {str(i) for i in params.get("mail_ids") or []}


def expired(mail: dict, now: int) -> bool:
    duration = int(mail.get("duration") or 0)
    return duration > 0 and int(mail.get("createAt") or 0) + duration < now


def apply(mails: list, key: str, params: dict, now: int):
    """Apply one mail command to `mails` (in place). Returns (changed mails, ids) for the reply."""
    if key == "mail/delete_mails":
        ids = _ids(params)
        gone = [m["id"] for m in mails if m["id"] in ids]
        mails[:] = [m for m in mails if m["id"] not in ids]
        return [], gone
    if key == "mail/bookmark_mail":
        for m in mails:
            if m["id"] == str(params.get("mail_id")):
                m["bookmark"] = 1 if params.get("bookmark") else 0
                m["updateAt"] = now
        return [], []
    if key == "mail/read_mails":
        ids = _ids(params)
        for m in mails:
            if m["id"] in ids and m.get("status", NEW) == NEW:
                m["status"] = READ
                m["updateAt"] = now
        return [], []
    if key == "mail/receive_mails":
        ids = _ids(params)
        got = [m for m in mails if m["id"] in ids and m.get("status") != RECEIVED and not expired(m, now)]
        for m in got:
            m.update(status=RECEIVED, updateAt=now, receivedAt=now)
        return got, sorted((m["id"] for m in got), key=int)
    return [], []


class Mailbox:
    """The account's mails (stored in account data["mails"])."""

    def __init__(self, account):
        self.acc = account

    @property
    def mails(self) -> list:
        return self.acc.data.setdefault("mails", [])

    def listed(self) -> list:
        now = int(time.time())
        return sorted((m for m in self.mails if not expired(m, now)),
                      key=lambda m: (int(m.get("createAt") or 0), int(m["id"])), reverse=True)

    def exist(self) -> bool:
        return any(m.get("status") != RECEIVED and m.get("items") for m in self.listed())

    def handle(self, key: str, params: dict, reply: dict) -> bool:
        """Answer a mail/* command from the stored mailbox. False for commands it doesn't handle."""
        qid = reply.get("qid")
        if key == "mail/get_mail_list":
            reply["mails"] = [dict(m) for m in self.listed()]
            return True
        if key == "mail/get_mail_exist":
            reply["mail_exist"] = self.exist()
            return True
        if key not in ("mail/delete_mails", "mail/bookmark_mail", "mail/read_mails", "mail/receive_mails"):
            return False
        got, ids = apply(self.mails, key, params, int(time.time()))
        keep = {k: reply[k] for k in ("service_server_time", "reset_resp") if k in reply}
        reply.clear()
        reply.update(res="ok", **keep, qid=qid)
        if key == "mail/delete_mails":
            reply["deleted_mail_ids"] = ids
        elif key == "mail/receive_mails":
            result = {}
            for m in got:
                for item, count in (m.get("items") or {}).items():
                    cat = "currency" if self.acc._category_of(item) == "currencies" else "items"
                    result.setdefault(cat, {}).setdefault(str(item), {"doc": {}, "diff": 0})["diff"] += int(count)
            reply["item_result"] = result
            reply["received_mail_ids"] = ids
        self.acc.save()
        return True
