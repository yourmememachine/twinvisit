from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/'static/app.js').read_text(); MAIN=(ROOT/'app/main.py').read_text()
def test_shell91():
    assert 'SHELL_VERSION = 107' in MAIN and 'SHELL_VERSION = 107' in JS
    assert 'twinvisit-shell-v107' in (ROOT/'static/sw.js').read_text()
def test_picker_to_mic_asr():
    assert 'function listenLanguage(which)' in JS
    assert 'const lang = listenLanguage(which);' in JS
    assert '$("demo-language").value' in JS
    assert 'form.append("language", opts.lang || "en-US");' in JS
    assert 'rec.lang = opts.lang;' in JS
    # server passes allowed picker language into ASR
    assert 'lang = language if languages.is_allowed(language) else ""' in MAIN
    assert 'asr.transcribe, audio, lang' in MAIN
def test_clone_stale_english_not_forced():
    body=JS[JS.index('function listenLanguage'):JS.index('function continuousLoop')]
    assert 'chatState.lang, clone.language' in body
    assert '!cand.startsWith("en")' in body
    assert 'const pickerLang = listenLanguage("chat");' in JS
def test_maya_picker_all_languages():
    assert 'fillDemoLanguagePicker();' in JS
    assert 'TALK_LANGUAGES.forEach' in JS[JS.index('function fillDemoLanguagePicker'):JS.index('fillDemoLanguagePicker();')]

def test_voice_picker_agreement_beats_wrong_script():
    from app import languages
    # Telugu speech transcribed in Devanagari must still answer Telugu
    assert languages.resolve("बारत्दे सिराज़ तनी यहती",
        spoken_language="te-IN", picker_language="te-IN") == "te-IN"
    # typed Hindi script, no voice agreement -> Hindi
    assert languages.resolve("भारत की राजधानी क्या है",
        picker_language="te-IN") == "hi-IN"

def test_asr_garble_retry():
    from app.asr_worker import _is_repetition_garble
    assert _is_repetition_garble("నినినినినినినినినినినినినినిని")
    assert not _is_repetition_garble("भारत की राजधानी क्या है")
    s=(ROOT/'app/asr_worker.py').read_text()
    assert 'repetition_penalty=1.2' in s and 'beam_size=5' in s
