from pathlib import Path
from app import languages
ROOT = Path(__file__).resolve().parent.parent

def test_shell86():
    assert "SHELL_VERSION = 104" in (ROOT/"app/main.py").read_text()
    assert "twinvisit-shell-v104" in (ROOT/"static/sw.js").read_text()

def test_picker_wins_typed_english():
    assert languages.resolve("What is gravity?", spoken_language="en-US",
                             picker_language="te-IN") == "te-IN"
    assert languages.resolve("What is gravity?", picker_language="hi-IN") == "hi-IN"

def test_explicit_request_overrides_picker():
    assert languages.resolve("Answer in Hindi: what is gravity?",
                             spoken_language="te-IN",
                             picker_language="te-IN") == "hi-IN"
    assert languages.resolve("speak in telugu", picker_language="hi-IN") == "te-IN"

def test_script_and_default_picker():
    # Native script typed beats picker; default English picker
    # does not block detected Spanish.
    assert languages.resolve("భారతదేశ రాజధాని ఏది?", picker_language="es-ES") == "te-IN"
    assert languages.resolve("¿Cuál es la capital de la India?",
                             spoken_language="es-ES",
                             picker_language="en-US") == "es-ES"
    assert languages.resolve("hello how are you", picker_language="en-US") == "en-US"

def test_clone_home_language_no_picker():
    assert languages.resolve("What is gravity?", clone_language="te-IN") == "te-IN"
    assert languages.resolve("What is gravity?", clone_language="te-IN",
                             picker_language="en-US") == "en-US"

def test_clients_send_picker_separately():
    js = (ROOT/"static/app.js").read_text()
    assert "language: picked" in js          # demo picker
    assert "language: pickerLang || lang" in js  # clone selected
    main = (ROOT/"app/main.py").read_text()
    assert main.count("picker_language=getattr(body") == 2
