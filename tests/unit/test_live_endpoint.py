from app.agent.worker import create_model


def test_livekit_google_model_explicitly_routes_to_live_beta_endpoint(settings):
    # google-genai 3.0 defaults to v1, which returned HTTP 404 for Live.
    # Verify the real plugin retains an explicit Live endpoint override.
    model = create_model(settings)
    assert model._opts.api_version == 'v1beta'
    assert model._opts.model == settings.gemini_model
    assert model._opts.input_audio_transcription.language_codes == ['ar', 'en']
    assert 'خالد' in model._opts.input_audio_transcription.custom_vocabulary


def test_modes_share_working_voice_runtime_without_overriding_interrupt_defaults(monkeypatch):
    from app.agent import worker
    calls = []
    monkeypatch.setattr(worker, 'AgentSession', lambda **kwargs: calls.append(kwargs))
    worker.create_session('native-model')
    assert calls == [{'llm': 'native-model', 'allow_interruptions': True}]


def test_local_instructions_match_confirmed_working_baseline(settings):
    from app.agent.worker import build_instructions
    local = build_instructions(settings, 'local')
    assert 'Respond naturally to each question' in local
    assert 'silent meeting metadata updates' not in local
