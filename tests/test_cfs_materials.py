import copy
import json
import threading

import pytest
from websockets.sync.server import serve

import cfs_materials as cfs


def sample():
    return {"deviceState": 0, "feedState": 0, "cfsConnect": 1,
            "boxsInfo": {"materialBoxs": [{"id": 1, "type": 0, "state": 1,
                "materials": [{"id": 0, "state": 1, "rfid": "p", "vendor": "Generic", "type": "PLA", "name": "PLA", "color": "#0000000", "minTemp": 190, "maxTemp": 240, "pressure": .04}]}]},
            "retMaterials": [{"base": {"id": "p", "brand": "Generic", "meterialType": "PLA", "name": "PLA", "minTemp": 190, "maxTemp": 240}, "kvParam": {"pressure_advance": "0.04"}}]}


@pytest.mark.parametrize('field,value', [('deviceState', None), ('deviceState', 1), ('feedState', 2), ('cfsConnect', 0)])
def test_refuses_unsafe_status(field, value):
    data = sample(); data[field] = value
    with pytest.raises(cfs.CfsError): cfs.target(data, '1A', 'p', '#ffffff')


@pytest.mark.parametrize('state', [0, 2, None, True])
def test_refuses_non_editable_slot(state):
    data = sample(); data['boxsInfo']['materialBoxs'][0]['materials'][0]['state'] = state
    with pytest.raises(cfs.CfsError): cfs.target(data, '1A', 'p', '#ffffff')


def test_rejects_unknown_profile_and_multicolor():
    data = sample()
    with pytest.raises(cfs.CfsError): cfs.target(data, '1A', 'missing', '#ffffff')
    with pytest.raises(cfs.CfsError): cfs.target(data, '1A', 'p', '#ffffff,#000000')
    target = cfs.target(data, '1A', 'p', '#ffffff')
    assert target['color'] == '#0ffffff' and target['boxId'] == 1


def test_simulated_websocket_read_write_readback(monkeypatch):
    data = sample(); commands = []
    def handler(ws):
        ws.send(json.dumps({k: data[k] for k in ('deviceState', 'feedState', 'cfsConnect')}))
        try:
            for message in ws:
                request = json.loads(message); commands.append(request)
                if request['method'] == 'get':
                    ws.send(json.dumps({'boxsInfo': data['boxsInfo'], 'retMaterials': data['retMaterials']}))
                else:
                    desired = request['params']['modifyMaterial']
                    data['boxsInfo']['materialBoxs'][0]['materials'][0].update(desired)
                    ws.send(json.dumps({'modifyMaterial': 0}))
        except Exception:
            pass
    try:
        server = serve(handler, '127.0.0.1', 0)
    except PermissionError:
        pytest.skip('Loopback binding is unavailable in this sandbox')
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    port = server.socket.getsockname()[1]
    monkeypatch.setattr(cfs, 'endpoint', lambda _: f'ws://127.0.0.1:{port}/')
    try:
        ws = cfs.connect('http://fake'); first = cfs.snapshot(ws)
        desired = cfs.target(first, '1A', 'p', '#ffffff'); cfs.send(ws, desired); ws.close()
        ws = cfs.connect('http://fake'); readback = cfs.snapshot(ws); ws.close()
        assert cfs.matches(cfs.editable(readback, '1A'), desired)
        assert [cmd['method'] for cmd in commands] == ['get', 'set', 'get']
    finally:
        server.shutdown(); thread.join()


def test_preview_apply_single_use_and_changed_mapping(monkeypatch, tmp_path):
    import main
    data = sample()
    cfg = {'moonraker_url': 'http://fake:7125', 'cfs_material_writes': True, 'spoolman': {'url': 'http://spool', 'slot_mappings': {'1A': 9}}}
    spool = {'id': 9, 'filament': {'id': 10, 'material': 'PLA', 'color_hex': 'ffffff'}}
    monkeypatch.setattr(main, 'load_config', lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(main, 'load_state', lambda: type('State', (), {'job_track_name': ''})())
    monkeypatch.setattr(main, '_http_get_json', lambda *a: {'result': {'status': {'print_stats': {'state': 'standby'}}}})
    monkeypatch.setattr(main, '_spoolman_get_spool', lambda *a: copy.deepcopy(spool))
    monkeypatch.setattr(main, 'CFS_HISTORY_PATH', tmp_path / 'history.json')
    class WS:
        def close(self): pass
    monkeypatch.setattr(cfs, 'connect', lambda *a: WS())
    monkeypatch.setattr(cfs, 'snapshot', lambda *a: copy.deepcopy(data))
    sent = []
    def send(ws, desired):
        sent.append(desired)
        data['boxsInfo']['materialBoxs'][0]['materials'][0].update(desired)
    monkeypatch.setattr(cfs, 'send', send)
    result = main.api_cfs_preview(main.CfsPreviewRequest(slot='1A', spool_id=9, profile_id='p')).result
    main.api_cfs_apply(main.CfsApplyRequest(token=result['token']))
    assert len(sent) == 1
    with pytest.raises(main.HTTPException): main.api_cfs_apply(main.CfsApplyRequest(token=result['token']))
    result = main.api_cfs_preview(main.CfsPreviewRequest(slot='1A', spool_id=9, profile_id='p')).result
    cfg['spoolman']['slot_mappings']['1A'] = 8
    with pytest.raises(main.HTTPException): main.api_cfs_apply(main.CfsApplyRequest(token=result['token']))
    assert len(sent) == 1


def test_simulated_slot_1b_color_change_and_restore(monkeypatch, tmp_path):
    import main
    data = sample()
    data['boxsInfo']['materialBoxs'][0]['materials'][0]['id'] = 1
    cfg = {'moonraker_url': 'http://fake:7125', 'cfs_material_writes': True, 'spoolman': {'url': 'http://spool', 'slot_mappings': {'1B': 6}}}
    spool = {'id': 6, 'filament': {'id': 6, 'material': 'PLA', 'color_hex': 'ffd10e'}}
    monkeypatch.setattr(main, 'load_config', lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(main, 'load_state', lambda: type('State', (), {'job_track_name': ''})())
    monkeypatch.setattr(main, '_http_get_json', lambda *a: {'result': {'status': {'print_stats': {'state': 'standby'}}}})
    monkeypatch.setattr(main, '_spoolman_get_spool', lambda *a: copy.deepcopy(spool))
    monkeypatch.setattr(main, 'CFS_HISTORY_PATH', tmp_path / 'history.json')
    class WS:
        def close(self): pass
    monkeypatch.setattr(cfs, 'connect', lambda *a: WS())
    monkeypatch.setattr(cfs, 'snapshot', lambda *a: copy.deepcopy(data))
    sent = []
    def send(ws, desired):
        sent.append(copy.deepcopy(desired))
        data['boxsInfo']['materialBoxs'][0]['materials'][0].update(desired)
    monkeypatch.setattr(cfs, 'send', send)
    for color in ('ffd10e', '000000'):
        spool['filament']['color_hex'] = color
        preview = main.api_cfs_preview(main.CfsPreviewRequest(slot='1B', spool_id=6, profile_id='p')).result
        main.api_cfs_apply(main.CfsApplyRequest(token=preview['token']))
        assert data['boxsInfo']['materialBoxs'][0]['materials'][0]['color'] == '#0' + color
    assert len(sent) == 2 and all(item['id'] == 1 for item in sent)


@pytest.fixture
def api_fixture(monkeypatch, tmp_path):
    import main
    data = sample()
    cfg = {'moonraker_url': 'http://fake:7125', 'cfs_material_writes': True, 'spoolman': {'url': 'http://spool', 'slot_mappings': {'1A': 9}}}
    spool = {'id': 9, 'filament': {'id': 10, 'material': 'PLA', 'color_hex': 'ffffff'}}
    status = {'result': {'status': {'print_stats': {'state': 'standby'}}}}
    state = type('State', (), {'job_track_name': ''})()
    monkeypatch.setattr(main, 'load_config', lambda: copy.deepcopy(cfg))
    monkeypatch.setattr(main, 'load_state', lambda: state)
    monkeypatch.setattr(main, '_http_get_json', lambda *a: copy.deepcopy(status))
    monkeypatch.setattr(main, '_spoolman_get_spool', lambda *a: copy.deepcopy(spool))
    monkeypatch.setattr(main, 'CFS_HISTORY_PATH', tmp_path / 'history.json')
    class WS:
        def close(self): pass
    monkeypatch.setattr(cfs, 'connect', lambda *a: WS())
    monkeypatch.setattr(cfs, 'snapshot', lambda *a: copy.deepcopy(data))
    sent = []
    monkeypatch.setattr(cfs, 'send', lambda ws, target: sent.append(target))
    def preview(): return main.api_cfs_preview(main.CfsPreviewRequest(slot='1A', spool_id=9, profile_id='p')).result
    return main, data, cfg, spool, status, state, sent, preview


def test_context_blocks_multicolor_and_moonraker_error(api_fixture):
    main, data, cfg, spool, status, state, sent, preview = api_fixture
    spool['filament']['multi_color_hexes'] = ['ff0000', '0000ff']
    with pytest.raises(main.HTTPException): preview()
    spool['filament'].pop('multi_color_hexes')
    status['error'] = {'message': 'failure'}
    with pytest.raises(main.HTTPException): preview()
    assert not sent


@pytest.mark.parametrize('reason', ['disabled', 'tracking', 'paused', 'material'])
def test_preview_blocks_unsafe_context(api_fixture, reason):
    main, data, cfg, spool, status, state, sent, preview = api_fixture
    if reason == 'disabled': cfg['cfs_material_writes'] = False
    if reason == 'tracking': state.job_track_name = 'print.gcode'
    if reason == 'paused': status['result']['status']['print_stats']['state'] = 'paused'
    if reason == 'material': spool['filament']['material'] = 'PETG'
    with pytest.raises(main.HTTPException): preview()
    assert not sent


def test_apply_expired_or_changed_printer_state(api_fixture):
    main, data, cfg, spool, status, state, sent, preview = api_fixture
    first = preview(); main.CFS_PREVIEWS[first['token']]['expires'] = 0
    with pytest.raises(main.HTTPException): main.api_cfs_apply(main.CfsApplyRequest(token=first['token']))
    second = preview(); data['deviceState'] = 1
    with pytest.raises(main.HTTPException): main.api_cfs_apply(main.CfsApplyRequest(token=second['token']))
    assert not sent


def test_apply_noop_and_uncertain_do_not_resend(api_fixture):
    main, data, cfg, spool, status, state, sent, preview = api_fixture
    spool['filament']['color_hex'] = '000000'
    first = preview()
    result = main.api_cfs_apply(main.CfsApplyRequest(token=first['token'])).result
    assert result['status'] == 'unchanged' and not sent
    spool['filament']['color_hex'] = 'ffffff'
    second = preview()
    with pytest.raises(main.HTTPException): main.api_cfs_apply(main.CfsApplyRequest(token=second['token']))
    assert len(sent) == 1
    assert main._cfs_load_history()[-1]['status'] == 'uncertain'
    with pytest.raises(main.HTTPException): main.api_cfs_apply(main.CfsApplyRequest(token=second['token']))
    assert len(sent) == 1


def test_preference_rejects_wrong_filament(api_fixture):
    main, data, cfg, spool, status, state, sent, preview = api_fixture
    with pytest.raises(main.HTTPException):
        main.api_cfs_preference(main.CfsPreferenceRequest(slot='1A', spool_id=9, filament_id=11, profile_id='p'))
    assert not sent
