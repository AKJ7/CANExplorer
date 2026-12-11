import pytest

from can_explorer.core.hil.variables import (
    Declarations,
    VariableDeclaration,
    VariableError,
    Variables,
    check_name,
    import_vsysvar,
    load_declarations,
    parse_value_text,
    save_declarations,
)


def test_names_and_namespaces():
    assert check_name(' Bench::KL15 ') == 'Bench::KL15'
    declaration = VariableDeclaration('Plant::Engine::Speed')
    assert declaration.namespace == 'Plant::Engine' and declaration.short_name == 'Speed'
    for bad in ('', 'a b', 'Bench::', '::x', '1abc', 'a:b'):
        with pytest.raises(VariableError):
            check_name(bad)


@pytest.mark.parametrize(
    'declaration, value, expected',
    [
        (VariableDeclaration('b', 'bool'), True, True),
        (VariableDeclaration('b', 'bool'), 1, True),
        (VariableDeclaration('i', 'int', minimum=0, maximum=10), 7.0, 7),
        (VariableDeclaration('f', 'float', minimum=-1, maximum=1), 1, 1.0),
        (VariableDeclaration('s', 'string'), 'text', 'text'),
        (VariableDeclaration('e', 'enum', values={0: 'Off', 1: 'On'}), 'On', 1),
        (VariableDeclaration('e', 'enum', values={0: 'Off', 1: 'On'}), 0, 0),
        (VariableDeclaration('a', 'array', length=2, element='int', maximum=5), [1, 2.0], [1, 2]),
        (VariableDeclaration('a', 'array', element='float'), (0.5,), [0.5]),
    ],
)
def test_values_are_converted_to_the_declared_type(declaration, value, expected):
    result = declaration.coerce(value)
    assert result == expected and type(result) is type(expected)


@pytest.mark.parametrize(
    'declaration, value, message',
    [
        (VariableDeclaration('b', 'bool'), 2, 'true/false'),
        (VariableDeclaration('b', 'bool'), 'yes', 'true/false'),
        (VariableDeclaration('i', 'int'), 2.5, 'not an integer'),
        (VariableDeclaration('i', 'int', maximum=10, unit='V'), 11, 'above the maximum 10 V'),
        (VariableDeclaration('f', 'float', minimum=0), -0.1, 'below the minimum'),
        (VariableDeclaration('f', 'float'), 'x', 'not a number'),
        (VariableDeclaration('f', 'float', minimum=0), float('nan'), 'not a number'),
        (VariableDeclaration('s', 'string'), 3, 'not a text'),
        (VariableDeclaration('e', 'enum', values={0: 'Off'}), 'On', 'not one of Off'),
        (VariableDeclaration('e', 'enum', values={0: 'Off'}), 3, 'no value name'),
        (VariableDeclaration('a', 'array', length=2), [1], '1 elements instead of 2'),
        (VariableDeclaration('a', 'array', maximum=1), [0, 2], 'a[1]: 2 is above'),
    ],
)
def test_wrong_values_are_refused_never_clamped(declaration, value, message):
    with pytest.raises(VariableError, match=message.replace('[', r'\[').replace(']', r'\]')):
        declaration.coerce(value)


def test_invalid_declarations():
    with pytest.raises(VariableError, match='type is one of'):
        VariableDeclaration('x', 'double')
    with pytest.raises(VariableError, match='enum needs value names'):
        VariableDeclaration('x', 'enum')
    with pytest.raises(VariableError, match='above the maximum'):
        VariableDeclaration('x', 'float', minimum=5, maximum=1)
    with pytest.raises(VariableError, match='above the maximum'):
        VariableDeclaration('x', 'float', maximum=1, initial=2)
    with pytest.raises(VariableError, match='int or float'):
        VariableDeclaration('x', 'array', element='string')


def test_defaults_and_display():
    assert VariableDeclaration('x', 'float', minimum=5, maximum=9).default() == 5.0
    assert VariableDeclaration('x', 'int', minimum=-9, maximum=-2).default() == -2
    assert VariableDeclaration('x', 'enum', values={3: 'A', 1: 'B'}).default() == 1
    assert VariableDeclaration('x', 'array', length=3, element='int').default() == [0, 0, 0]
    assert VariableDeclaration('x', 'float', initial=1.5).default() == 1.5
    assert VariableDeclaration('x', 'float', unit='V').value_text(12.0) == '12 V'
    assert VariableDeclaration('x', 'enum', values={1: 'On'}).value_text(1) == 'On (1)'


def test_declaration_round_trip_and_file(tmp_path):
    declarations = [
        VariableDeclaration('Bench::KL30', 'float', 'V', 0, 16, 12.0, 'Battery', read_only=False),
        VariableDeclaration('Bench::Mode', 'enum', values={0: 'Off', 1: 'Run'}, read_only=True),
        VariableDeclaration('Plant::Temps', 'array', length=2, element='float'),
    ]
    for declaration in declarations:
        assert VariableDeclaration.from_dict(declaration.to_dict()) == declaration
    path = save_declarations(declarations, tmp_path / 'vars.json')
    loaded, problems = load_declarations(path)
    assert problems == [] and list(loaded) == declarations
    bad, problems = Declarations.from_list([{'name': 'ok'}, {'name': 'bad name'}, {'type': 'float'}])
    assert bad.names == ['ok'] and len(problems) == 2
    (tmp_path / 'other.json').write_text('{"format": "x"}')
    with pytest.raises(VariableError, match='not a variable declaration file'):
        load_declarations(tmp_path / 'other.json')


def test_variables_check_declared_names_and_warn_once_about_others():
    changes, warnings = [], []
    variables = Variables(lambda name, value: changes.append((name, value)), warn=warnings.append)
    variables['free'] = 'anything'  # Nothing declared yet: no warnings, as before declarations existed
    assert warnings == []
    variables.declare(VariableDeclaration('Bench::KL15', 'bool'))
    assert variables['Bench::KL15'] is False and ('Bench::KL15', False) in changes
    variables.set('Bench::KL15', 1)
    assert variables['Bench::KL15'] is True
    with pytest.raises(VariableError):
        variables.set('Bench::KL15', 'on')
    assert variables['Bench::KL15'] is True
    variables['other'] = 1
    variables['other'] = 2
    assert warnings == ["Variable 'other' is not declared"]


def test_read_only_variables_refuse_user_writes_only():
    variables = Variables(lambda name, value: None)
    variables.declare(VariableDeclaration('Measured', 'float', read_only=True))
    variables.set('Measured', 3.0)  # Bindings, nodes and tests may write it
    with pytest.raises(VariableError, match='read-only'):
        variables.set_by_user('Measured', 4.0)
    assert variables['Measured'] == 3.0


def test_redeclaring_keeps_a_fitting_value_unless_reset():
    variables = Variables(lambda name, value: None)
    variables.declare(VariableDeclaration('x', 'float', maximum=100))
    variables['x'] = 50.0
    variables.declare(VariableDeclaration('x', 'float', maximum=60, unit='V'), reset=False)
    assert variables['x'] == 50.0
    variables.declare(VariableDeclaration('x', 'float', maximum=10), reset=False)
    assert variables['x'] == 0.0  # 50 no longer fits: back to the default
    variables.set_declarations([VariableDeclaration('y', 'int', initial=3)])
    assert variables.declarations.names == ['y'] and variables['y'] == 3 and variables['x'] == 0.0


def test_parse_value_text():
    assert parse_value_text('true') is True
    assert parse_value_text('0x10') == 16
    assert parse_value_text('1.5') == 1.5
    assert parse_value_text('[1, 2.5]') == [1, 2.5]
    assert parse_value_text(' On ') == 'On'


VSYSVAR = """<?xml version="1.0" encoding="utf-8"?>
<systemvariables version="4">
  <namespace name="" comment="" interface="">
    <namespace name="Bench" comment="" interface="">
      <variable anlyzLocal="2" readOnly="false" valueSequence="false" unit="V" name="KL30" comment="Battery"
                bitcount="64" isSigned="true" encoding="65001" type="float" startValue="12" minValue="0"
                maxValue="16" />
      <variable anlyzLocal="2" readOnly="true" valueSequence="false" unit="" name="Ignition" comment=""
                bitcount="32" isSigned="true" encoding="65001" type="int" startValue="0" minValue="0" maxValue="0">
        <valuetable definesMinMax="true">
          <valuetableentry value="0" lowerBound="0" upperBound="0" description="Off" />
          <valuetableentry value="1" lowerBound="1" upperBound="1" description="On" />
        </valuetable>
      </variable>
      <variable name="Label" type="string" startValue="bench 1" />
      <variable name="Samples" type="floatarray" arrayLength="4" />
      <variable name="Record" type="struct" />
      <variable name="Odd" type="int" fancy="1" />
    </namespace>
  </namespace>
  <other />
</systemvariables>
"""


def test_import_vsysvar(tmp_path):
    path = tmp_path / 'bench.vsysvar'
    path.write_text(VSYSVAR)
    declarations, problems = load_declarations(path)
    assert declarations.names == ['Bench::KL30', 'Bench::Ignition', 'Bench::Label', 'Bench::Samples', 'Bench::Odd']
    kl30 = declarations.get('Bench::KL30')
    assert (kl30.type, kl30.unit, kl30.minimum, kl30.maximum, kl30.initial) == ('float', 'V', 0, 16, 12.0)
    assert kl30.description == 'Battery'
    ignition = declarations.get('Bench::Ignition')
    assert ignition.type == 'enum' and ignition.values == {0: 'Off', 1: 'On'} and ignition.read_only
    assert declarations.get('Bench::Label').initial == 'bench 1'
    samples = declarations.get('Bench::Samples')
    assert (samples.type, samples.length, samples.element) == ('array', 4, 'float')
    assert any('Record' in problem and 'struct' in problem for problem in problems)
    assert any("'fancy'" in problem for problem in problems)
    assert any('<other>' in problem for problem in problems)
    assert not any('anlyzLocal' in problem for problem in problems)
    (tmp_path / 'broken.vsysvar').write_text('<systemvariables')
    with pytest.raises(VariableError):
        import_vsysvar(tmp_path / 'broken.vsysvar')
