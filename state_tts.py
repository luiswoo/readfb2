import json
import threading
import time
from dataclasses import dataclass, field
from pathlib import Path
from typing import Callable, Dict, Optional

try:
    import speechd
except ImportError:
    speechd = None


DEFAULT_CONFIG_PATH = Path.home() / ".config" / "readfb2" / "state.json"


@dataclass
class AppState:
    last_book: Optional[str] = None
    last_directory: str = field(default_factory=lambda: str(Path.home()))
    positions: Dict[str, int] = field(default_factory=dict)
    chars_per_sec: float = 15.0  # Базовая скорость речи для таймера (~900 зн/мин)


class StateManager:
    def __init__(self, config_path: Path = DEFAULT_CONFIG_PATH):
        self.config_path = config_path
        self.state = self._load()

    def _load(self) -> AppState:
        if not self.config_path.exists():
            return AppState()

        try:
            data = json.loads(self.config_path.read_text(encoding="utf-8"))

            last_dir = data.get("last_directory", str(Path.home()))
            if not Path(last_dir).is_dir():
                last_dir = str(Path.home())

            return AppState(
                last_book=data.get("last_book"),
                last_directory=last_dir,
                positions=data.get("positions", {}),
                chars_per_sec=float(data.get("chars_per_sec", 15.0)),
            )
        except Exception:
            return AppState()

    def save(self) -> None:
        self.config_path.parent.mkdir(parents=True, exist_ok=True)

        payload = {
            "last_book": self.state.last_book,
            "last_directory": self.state.last_directory,
            "positions": self.state.positions,
            "chars_per_sec": round(self.state.chars_per_sec, 2),
        }

        tmp_path = self.config_path.with_suffix(".tmp")
        tmp_path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")
        tmp_path.replace(self.config_path)

    def get_position(self, book_path: Path) -> int:
        return self.state.positions.get(str(book_path.resolve()), 0)

    def update_book_progress(self, book_path: Path, paragraph_index: int) -> None:
        resolved = str(book_path.resolve())

        self.state.last_book = resolved
        self.state.positions[resolved] = paragraph_index
        self.state.last_directory = str(book_path.resolve().parent)

    def update_directory(self, directory: Path) -> None:
        if directory.is_dir():
            self.state.last_directory = str(directory.resolve())


class ReadingTimer:
    """Динамический расчет оставшегося времени озвучивания (как в Балаболке)."""

    def __init__(self, initial_cps: float = 15.0):
        self.chars_per_sec = max(5.0, min(50.0, initial_cps))
        self._utterance_start: Optional[float] = None
        self._utterance_chars: int = 0

    def start_measurement(self, char_count: int) -> None:
        self._utterance_start = time.monotonic()
        self._utterance_chars = char_count

    def finish_measurement(self) -> float:
        """Вызывается при естественном завершении абзаца. Возвращает актуальный CPS."""
        if self._utterance_start is None or self._utterance_chars < 15:
            self._utterance_start = None
            return self.chars_per_sec

        elapsed = time.monotonic() - self._utterance_start
        self._utterance_start = None

        if elapsed > 0.3:
            measured_cps = self._utterance_chars / elapsed

            # Отсекаем явные выбросы (паузы/сбои), обновляем скользящим средним.
            if 4.0 <= measured_cps <= 45.0:
                self.chars_per_sec = self.chars_per_sec * 0.8 + measured_cps * 0.2

        return self.chars_per_sec

    def cancel_measurement(self) -> None:
        self._utterance_start = None

    def format_remaining(self, remaining_chars: int) -> str:
        if remaining_chars <= 0:
            return "~00:00:00"

        total_seconds = int(remaining_chars / self.chars_per_sec)
        hours, rem = divmod(total_seconds, 3600)
        minutes, seconds = divmod(rem, 60)

        return f"~{hours:02d}:{minutes:02d}:{seconds:02d}"


class TTSController:
    """Обертка над speech-dispatcher для строго поабзацного чтения без дедлоков."""

    def __init__(self, on_paragraph_finished: Callable[[], None]):
        self.on_paragraph_finished = on_paragraph_finished
        self.client: Optional["speechd.SSIPClient"] = None
        self.is_speaking: bool = False
        self._lock = threading.Lock()
        self._generation: int = 0

    @property
    def available(self) -> bool:
        return speechd is not None

    def connect(self) -> bool:
        if not self.available:
            return False

        if self.client is not None:
            return True

        try:
            self.client = speechd.SSIPClient("readfb2")
            return True
        except Exception:
            self.client = None
            return False

    def speak_paragraph(self, text: str, interrupt: bool = True) -> bool:
        """Озвучивает один абзац. interrupt=False при переходе по окончании предыдущего."""
        if not self.connect() or self.client is None:
            return False

        clean_text = text.strip()

        if not clean_text:
            threading.Thread(target=self.on_paragraph_finished, daemon=True).start()
            return True

        with self._lock:
            self._generation += 1
            current_gen = self._generation
            self.is_speaking = True

            if interrupt:
                try:
                    self.client.cancel()
                except Exception:
                    pass

            def _callback(callback_type, index_mark=None):
                if callback_type == speechd.CallbackType.END:
                    with self._lock:
                        if current_gen != self._generation or not self.is_speaking:
                            return

                    threading.Thread(target=self.on_paragraph_finished, daemon=True).start()

            try:
                self.client.speak(
                    clean_text,
                    callback=_callback,
                    event_types=(speechd.CallbackType.END,),
                )
                return True
            except Exception:
                self.is_speaking = False
                return False

    def stop(self) -> None:
        """Мгновенно останавливает синтез и чистит очередь демона."""
        with self._lock:
            self._generation += 1
            self.is_speaking = False

            if self.client is not None:
                try:
                    self.client.cancel()
                except Exception:
                    pass

    def close(self) -> None:
        self.stop()

        if self.client is not None:
            try:
                self.client.close()
            except Exception:
                pass

            self.client = None


if __name__ == "__main__":
    # Быстрый тест соединения с speech-dispatcher и зачитывания 2 абзацев.
    done_event = threading.Event()

    phrases = [
        "Проверка связи со спич диспатчером. Первый абзац.",
        "Второй абзац пошёл с естественной паузой после первого.",
    ]

    state = {"idx": 0}

    def next_phrase():
        state["idx"] += 1

        if state["idx"] < len(phrases):
            tts.speak_paragraph(phrases[state["idx"]])
        else:
            tts.stop()
            done_event.set()

    tts = TTSController(on_paragraph_finished=next_phrase)

    if not tts.connect():
        print(
            "Ошибка: не удалось подключиться к speech-dispatcher "
            "(проверьте python3-speechd и сервис speech-dispatcher)."
        )
    else:
        print("Озвучиваю 2 тестовых абзаца...")
        tts.speak_paragraph(phrases[0])
        done_event.wait(timeout=20)
        tts.close()
        print("Готово.")
