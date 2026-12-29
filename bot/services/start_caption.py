"""Моноширинные подписи к зеркальцу Лизы по /start."""
from pathlib import Path
from random import choice

from .. import request_runtime

MIRROR = Path(__file__).resolve().parents[1] / "assets" / "start-mirror.jpg"

_TITLE = """  ▄███  █   █  ▀███▄   ▄█▄
  █  █  █  ██      █  █▀ ▀█
  █  █  █ █ █   ▀██   █▄▄▄█
  █  █  ██  █      █  █   █
 ▀▀  █  █   █  ▄███▀  █   █"""

_COUNTER = """  вы здесь     [000001]
  я здесь      [000001]"""

# Номера эскизов сохраняются между запусками. Пробелы и пустые строки входят в рисунок.
CAPTIONS = {
    1: f"""{_TITLE}
 ░░  ░  ▒   ░  ░░░░   ░   ░
  ░     ░      ░        ░

 ༺♡༻ в   я б л о к а х ༺♡༻

  Ты пишешь мне,
  а в моём саду

             з
    ( o o)   р   (o o )
             е е  е
         ░   е      ░
             т

         ещё   одна
      с т р а н и ц а
       моего дневника.

  ═══ஓ๑♡๑ஓ═══ஓ๑♡๑ஓ═══

{_COUNTER}""",
    2: rf"""     .  *  .  +  .  *  .
{_TITLE}
 ▒▒  ▒  ░   ▒  ▒▒▒▒   ▒   ▒
  ░  ░      ░    ░        ░

 ¸.•*´в   я б л о к а х`*•.¸

  Ты пишешь мне,
  а в моём саду

     ｡       з       ｡
   (\_/)     р     (\_/)
   ( . .)    е    (. . )
   / >♡      е      ♡< \
             т

         ещё   одна
      с т р а н и ц а
       моего дневника.

  ░▒▓█ ♥ █▓▒░▒▓█ ♥ █▓▒░

{_COUNTER}""",
    3: f"""          ༺ཌ♡ད༻

{_TITLE}
 ▓▓  ▓  ▓   ▓  ▓▓▓▓   ▓   ▓
 ░░  ░  ░   ░  ░░░░   ░   ░

 ❦   в   я б л о к а х   ❦
  ╚═══ஓ๑♡๑ஓ═══ஓ๑♡๑ஓ═══╝

  Ты пишешь мне,
  а в моём саду
             з
      ❧      р      ☙
         °   е   °
      ☙      е      ❧
             т
         ещё   одна
      с т р а н и ц а
       моего дневника.

     ༺═───────────═༻

{_COUNTER}""",
    5: f"""{_TITLE}
 ▒▒  ░  ░   ▒  ░▒▒░   ▒   ░
 ░   ░ ░     ░  ░░     ░
         ░           ░

 ༺ в   я б л о к а х ༻
            о к а х ░
                а х

  Ты пишешь мне,
  а в моём саду
             з
         ░   р
             е  е
          е  е     е
      ♡      т          ♡

         ещё   одна
      с т р а н и ц а
       моего дневника.

   ( . .)───────────♡──

{_COUNTER}""",
    8: f"""{_TITLE}
 ░░  ░  ░   ░  ░░░░   ░   ░

  ♡░ в   я б л о к а х ░♡

   [██████████████░░] 87%

  Ты пишешь мне,
  а в моём саду

             з
       ░     р     ░
       ▒     е     ▒
       ▓     е     ▓
       █     т     █

         ещё   одна
      с т р а н и ц а
       моего дневника.

       ʚ(｡•́‿•̀｡)ɞ

{_COUNTER}""",
    11: f"""{_TITLE}
 ▓▓  ▒  ▓   ░  ░▓▒▓   ░   ▒
 ▒   ░      ░   ░▒     ░
 ░                 ░

 ༺░  в   я б л о к а х  ░༻

  Ты пишешь мне,
  а в моём саду

  ( . .)     з       (. . )
        (. .)р
             е   ( . .)
    ( . .)   е
             т      (. . )

         ещё   одна
      с т р а н и ц а
       моего дневника.

    ░▒▓█༺ ♡ ༻█▓▒░

{_COUNTER}""",
}


def choose(bot_id: int) -> tuple[int, str]:
    record = request_runtime.bot_state(request_runtime.load_state(), bot_id)
    previous = record.get("last_start_caption")
    number = choice([key for key in CAPTIONS if key != previous])
    return number, CAPTIONS[number]


def remember(bot_id: int, number: int) -> None:
    # За время отправки фото могла прийти новая команда со своим состоянием.
    request_runtime.check()
    state = request_runtime.load_state()
    request_runtime.bot_state(state, bot_id)["last_start_caption"] = number
    request_runtime.save_state(state)
