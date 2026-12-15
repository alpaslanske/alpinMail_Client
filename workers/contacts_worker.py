from PySide6.QtCore import QThread, Signal
from core.oauth_motoru import OAuthEngine
from core.contacts_motoru import ContactsEngine

class OAuthLoginWorker(QThread):
    login_success = Signal(dict)
    login_error = Signal(str)

    def __init__(self, oauth_engine: OAuthEngine, provider: str):
        super().__init__()
        self.oauth_engine = oauth_engine
        self.provider = provider

    def run(self):
        try:
            acc = self.oauth_engine.run_interactive_login(self.provider)
            self.login_success.emit(acc or {})
        except Exception as exc:
            self.login_error.emit(str(exc))


class ContactsSyncWorker(QThread):
    sync_finished = Signal(int)
    sync_error = Signal(str)

    def __init__(self, contacts_engine: ContactsEngine):
        super().__init__()
        self.contacts_engine = contacts_engine

    def run(self):
        try:
            count = self.contacts_engine.sync_all_accounts()
            self.sync_finished.emit(count)
        except Exception as exc:
            self.sync_error.emit(str(exc))
