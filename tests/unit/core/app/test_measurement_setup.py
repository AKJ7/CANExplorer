from can_explorer.core.app.measurement_setup import (
    FILTERS,
    SENDERS,
    SOURCES,
    VIEWS,
    build_graph,
    describe_workspace,
)

WORKSPACE = {
    'format': 'canexplorer-workspace',
    'version': 1,
    'connections': [
        {
            'name': 'Powertrain',
            'kind': 'bus',
            'settings': {'interface': 'VirtualBus', 'channel': 'pt'},
            'filter': '100-1FF',
            'simulation': {'scripts': ['scripts/engine_simulation.py'], 'running': False},
            'recordings': [
                {'name': 'Engine', 'path': 'logs/engine.blf', 'filter': '100'},
                {'name': 'Faults', 'path': 'logs/faults.asc', 'trigger': {'start': '7DF', 'pre': 1, 'post': 1}},
            ],
        },
        {'name': 'Body', 'kind': 'replay', 'path': 'logs/body.asc'},
    ],
    'gateway': {
        'enabled': True,
        'rules': [{'name': 'PT to body', 'source': 'Powertrain', 'destination': 'Body', 'filter': '100'}],
    },
}


def test_graph_of_a_workspace():
    graph = build_graph(describe_workspace(WORKSPACE))
    by_id = {node.id: node for node in graph.nodes}
    powertrain, body = by_id['c0:source'], by_id['c1:source']
    assert (powertrain.label, powertrain.column, powertrain.detail) == ('Powertrain', SOURCES, 'VirtualBus pt')
    assert body.detail == 'Playback of body.asc' and body.row > powertrain.row

    script = by_id['c0:sender:script:scripts/engine_simulation.py']
    assert (script.label, script.column, script.action) == ('engine_simulation.py', SENDERS, 'page:simulation')

    display_filter = by_id['c0:filter']
    assert display_filter.value == '100-1FF' and display_filter.edit == 'filter' and display_filter.column == FILTERS
    assert by_id['c1:filter'].detail == 'every frame'
    assert by_id['c0:views'].column == VIEWS

    engine, faults = by_id['c0:recording:block:1'], by_id['c0:recording:block:2']
    assert engine.detail == 'engine.blf, filter 100' and 'remove' in engine.edit
    assert faults.detail == 'faults.asc, every frame, trigger 7DF'
    assert {engine.row, faults.row} == {powertrain.row + 1, powertrain.row + 2}

    rule = by_id['gateway:0']
    assert rule.connection == 1 and rule.column == SENDERS and rule.action == 'tool:gateway'
    edges = {(edge.source, edge.target, edge.label) for edge in graph.edges}
    assert ('c0:source', 'gateway:0', 'receives') in edges and ('gateway:0', 'c1:source', 'forwards') in edges
    assert ('c0:source', 'c0:recording:block:1', 'records') in edges
    assert ('c0:source', 'c0:filter', '') in edges and ('c0:filter', 'c0:views', '') in edges
    assert graph.rows == 3 + 1 and graph.to_dict()['columns'][VIEWS] == 'Views'
    assert not any(node.active for node in graph.nodes if node.kind != 'filter')  # A workspace on disk runs nothing
    assert display_filter.active and not by_id['c1:filter'].active  # A filter box is active when it filters


def test_rows_do_not_overlap_between_connections():
    description = describe_workspace(WORKSPACE)
    graph = build_graph(description)
    for column in range(4):
        cells = [(node.row) for node in graph.nodes if node.column == column]
        assert len(cells) == len(set(cells)), column


def test_main_recording_cannot_be_removed_from_the_graph():
    graph = build_graph(
        {
            'connections': [
                {
                    'name': 'Bus',
                    'active': True,
                    'recordings': [{'id': 'main', 'name': 'Recording', 'file': 'a.blf', 'active': True}],
                }
            ]
        }
    )
    main = graph.node('c0:recording:main')
    assert main.active and main.edit == 'toggle'
