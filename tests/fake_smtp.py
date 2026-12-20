"""A scripted stand-in for smtplib.SMTP, shared by the Gmail tests (no network)."""


def new_world(*, login_error=None, send_errors=()):
    return {"instances": [], "logins": [], "sent": [], "quits": 0,
            "login_error": login_error, "send_errors": list(send_errors)}


class FakeSMTP:
    def __init__(self, world):
        self.w = world
        world["instances"].append(self)

    def ehlo(self): return (250, b"ok")
    def starttls(self): return (220, b"ready")

    def login(self, user, password):
        self.w["logins"].append((user, password))
        if self.w.get("login_error"):
            raise self.w["login_error"]

    def send_message(self, msg):
        err = self.w["send_errors"].pop(0) if self.w["send_errors"] else None
        if err:
            raise err
        self.w["sent"].append(msg)

    def quit(self): self.w["quits"] += 1
    def close(self): pass
