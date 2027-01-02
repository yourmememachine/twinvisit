from pathlib import Path
ROOT=Path(__file__).resolve().parent.parent
JS=(ROOT/'static/app.js').read_text()
def test_shell89():
 assert 'SHELL_VERSION = 136' in (ROOT/'app/main.py').read_text()
 assert 'twinvisit-shell-v136' in (ROOT/'static/sw.js').read_text()
def test_fast_single_pass_asr():
 s=(ROOT/'app/asr_worker.py').read_text()
 assert 'beam_size=1, best_of=1, temperature=0.0' in s
 assert 'min_silence_duration_ms=300' in s
 assert s.count('model().transcribe')==2  # fast + garble retry only
 assert 'language=base' in s
def test_silence_stop_shorter_no_filler():
 assert 'quietSince > 800' in JS and 'setTimeout(tick, 80)' in JS
 assert 'playInstantFiller' not in JS and 'prefetchDemoFiller' not in JS
 assert 'timeout: 30000' in JS
def test_brain_immediate_first_clause():
 assert 'opts.onSend(text, detected);' in JS
 assert 'first_clause' in (ROOT/'app/main.py').read_text()
