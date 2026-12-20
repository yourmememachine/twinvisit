"""The illustrated avatar: layered expression frames, self-hosted,
wired to the existing talk state machine."""
import os

ROOT = os.path.join(os.path.dirname(__file__), "..")
HTML = open(os.path.join(ROOT, "static/index.html")).read()
CSS = open(os.path.join(ROOT, "static/style.css")).read()
JS = open(os.path.join(ROOT, "static/app.js")).read()
SW = open(os.path.join(ROOT, "static/sw.js")).read()

FRAMES = [f"{c}{s}.webp" for c in ("maya", "clone")
          for s in ("", "-blink", "-talk", "-smile")]


def test_avatar_frames_exist_and_are_small():
    for name in FRAMES:
        path = os.path.join(ROOT, "static/avatar", name)
        assert os.path.isfile(path), name
        assert 5_000 < os.path.getsize(path) < 150_000, name


def test_figures_are_layered_portraits_not_css_faces():
    # Six figures in the markup: landing + demo are Maya, the rest
    # are the default clone figure.
    assert HTML.count('data-character="maya"') == 2
    assert HTML.count('data-character="clone"') == 4
    for layer in ("face-base", "face-smile", "face-talk", "face-blink"):
        assert HTML.count(layer) == 6, layer
    # The old CSS circle face is gone.
    assert "eye eye-left" not in HTML
    assert ".talk-avatar .eye" not in CSS
    assert ".talk-avatar .mouth" not in CSS


def test_expression_states_wired_to_state_machine():
    for present in ("@keyframes blink", "@keyframes breathe",
                    ".talk-avatar.greeting .face-smile",
                    ".talk-stage.speaking .face-talk",
                    "#chat-stage.thinking .talk-avatar",
                    "#chat-stage.listening .talk-avatar",
                    "prefers-reduced-motion"):
        assert present in CSS, present
    for present in ("avatarFigure", "greetAvatar", "mouth-pulse",
                    'avatarFigure("clone")'):
        assert present in JS, present


def test_avatar_assets_cached_in_shell_only():
    for name in FRAMES:
        assert f'"/avatar/{name}"' in SW, name
    # Shell cache still never touches account data.
    assert 'url.pathname.startsWith("/api/")' in SW
