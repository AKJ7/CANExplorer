"""Math channels: signals derived from plotted signals with an expression, e.g. ``speed_kmh = rpm * 0.12``.

Expressions use Python syntax, parsed into a small tree (never `eval`):

- signals by key: ``EngineData.EngineSpeed`` or ``sig('1A0[16|8@1+]')`` for keys that are not names (bit fields,
  intervals, other math channels with spaces); a bare name is another math channel (or a series of that key);
- numbers, ``pi``, ``e``; ``+ - * / // % **``, comparisons (true is 1, false 0), ``and``, ``or``, ``not``,
  ``a if condition else b``;
- functions: ``abs sqrt exp log log10 sin cos tan floor ceil round``, ``min(a, b)``, ``max(a, b)``,
  ``clip(x, low, high)``, ``where(condition, a, b)``;
- functions with memory: ``der(x)`` the derivative per second, ``integ(x)`` the integral over time (rectangles:
  values hold between samples), ``lowpass(x, tau)`` a first-order low-pass filter with time constant `tau` seconds,
  ``avg(x, n)`` the mean of the last `n` samples.

A channel is evaluated at every time any of its signals has a point, with each signal holding its last value
(signals hold their value between frames); `der` therefore differentiates over those times. Channels are evaluated
incrementally: only points newer than the last evaluation are computed, the functions with memory carry their state.
"""

import ast
import math
import re
from typing import Callable, Dict, Iterable, List, Mapping, Optional, Sequence, Set, Tuple

import numpy as np

PREFIX = 'ƒ '  # Key of a math channel's series: the prefix and its name
_NAME = re.compile(r'^[A-Za-z_][A-Za-z0-9_]*$')

_FUNCTIONS: Dict[str, Callable] = {
    'abs': np.abs,
    'sqrt': np.sqrt,
    'exp': np.exp,
    'log': np.log,
    'log10': np.log10,
    'sin': np.sin,
    'cos': np.cos,
    'tan': np.tan,
    'floor': np.floor,
    'ceil': np.ceil,
    'round': np.round,
}
_BINARY = {
    ast.Add: np.add,
    ast.Sub: np.subtract,
    ast.Mult: np.multiply,
    ast.Div: np.true_divide,
    ast.FloorDiv: np.floor_divide,
    ast.Mod: np.mod,
    ast.Pow: np.power,
}
_COMPARE = {
    ast.Lt: np.less,
    ast.LtE: np.less_equal,
    ast.Gt: np.greater,
    ast.GtE: np.greater_equal,
    ast.Eq: np.equal,
    ast.NotEq: np.not_equal,
}
_CONSTANTS = {'pi': math.pi, 'e': math.e}


class MathError(ValueError):
    pass


def channel_key(name: str) -> str:
    return PREFIX + name


# Expression tree: each node computes its values at the times `t` of one evaluation


class _Node:
    def evaluate(self, t: np.ndarray, inputs: Mapping[str, np.ndarray]) -> np.ndarray:
        raise NotImplementedError

    def reset(self) -> None:
        for child in self.children():
            child.reset()

    def children(self) -> Iterable['_Node']:
        return ()


class _Constant(_Node):
    def __init__(self, value: float):
        self.value = float(value)

    def evaluate(self, t, inputs):
        return np.full(t.size, self.value)


class _Signal(_Node):
    def __init__(self, key: str):
        self.key = key

    def evaluate(self, t, inputs):
        return inputs[self.key]


class _Apply(_Node):
    def __init__(self, function: Callable, arguments: Sequence[_Node]):
        self.function, self.arguments = function, list(arguments)

    def children(self):
        return self.arguments

    def evaluate(self, t, inputs):
        with np.errstate(all='ignore'):
            return np.asarray(self.function(*(argument.evaluate(t, inputs) for argument in self.arguments)), float)


class _Derivative(_Node):
    def __init__(self, argument: _Node):
        self.argument = argument
        self.reset()

    def children(self):
        return (self.argument,)

    def reset(self):
        self._last: Optional[Tuple[float, float]] = None
        if hasattr(self, 'argument'):
            self.argument.reset()

    def evaluate(self, t, inputs):
        values = self.argument.evaluate(t, inputs)
        start_t, start_v = self._last if self._last is not None else (np.nan, np.nan)
        times = np.concatenate([[start_t], t])
        series = np.concatenate([[start_v], values])
        with np.errstate(all='ignore'):
            result = np.diff(series) / np.diff(times)
        result[~np.isfinite(result)] = np.nan
        if t.size:
            self._last = (float(t[-1]), float(values[-1]))
        return result


class _Integral(_Node):
    def __init__(self, argument: _Node):
        self.argument = argument
        self.reset()

    def children(self):
        return (self.argument,)

    def reset(self):
        self._last: Optional[Tuple[float, float]] = None
        self._total = 0.0
        if hasattr(self, 'argument'):
            self.argument.reset()

    def evaluate(self, t, inputs):
        values = self.argument.evaluate(t, inputs)
        if not t.size:
            return values
        if self._last is None:
            previous_t = np.concatenate([[t[0]], t[:-1]])
            previous_v = np.concatenate([[0.0], values[:-1]])
        else:
            previous_t = np.concatenate([[self._last[0]], t[:-1]])
            previous_v = np.concatenate([[self._last[1]], values[:-1]])
        steps = np.nan_to_num(previous_v) * (t - previous_t)  # The value holds until the next sample
        result = self._total + np.cumsum(steps)
        self._total = float(result[-1])
        self._last = (float(t[-1]), float(values[-1]))
        return result


class _LowPass(_Node):
    def __init__(self, argument: _Node, tau: float):
        if tau <= 0:
            raise MathError('lowpass needs a time constant over 0 seconds')
        self.argument, self.tau = argument, tau
        self.reset()

    def children(self):
        return (self.argument,)

    def reset(self):
        self._last: Optional[Tuple[float, float]] = None
        if hasattr(self, 'argument'):
            self.argument.reset()

    def evaluate(self, t, inputs):
        values = self.argument.evaluate(t, inputs)
        result = np.empty(t.size)
        last = self._last
        for index in range(t.size):  # A recursive filter: one step per point (only new points are evaluated)
            value = values[index]
            if last is None or not math.isfinite(last[1]):
                output = value
            elif not math.isfinite(value):
                output = last[1]
            else:
                dt = max(0.0, t[index] - last[0])
                output = last[1] + (dt / (self.tau + dt)) * (value - last[1])
            result[index] = output
            last = (float(t[index]), float(output))
        self._last = last
        return result


class _Average(_Node):
    def __init__(self, argument: _Node, count: int):
        if count < 1:
            raise MathError('avg needs a count of 1 or more samples')
        self.argument, self.count = argument, int(count)
        self.reset()

    def children(self):
        return (self.argument,)

    def reset(self):
        self._history = np.empty(0)
        if hasattr(self, 'argument'):
            self.argument.reset()

    def evaluate(self, t, inputs):
        values = self.argument.evaluate(t, inputs)
        joined = np.concatenate([self._history, values])
        sums = np.concatenate([[0.0], np.cumsum(np.nan_to_num(joined))])
        ends = np.arange(self._history.size + 1, joined.size + 1)
        starts = np.maximum(0, ends - self.count)
        result = (sums[ends] - sums[starts]) / (ends - starts)
        self._history = joined[-(self.count - 1) :] if self.count > 1 else np.empty(0)
        return result


def _number_argument(node: ast.AST, function: str) -> float:
    if isinstance(node, ast.Constant) and isinstance(node.value, (int, float)) and not isinstance(node.value, bool):
        return float(node.value)
    if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
        return -_number_argument(node.operand, function)
    raise MathError(f'The second argument of {function} must be a number')


class _Compiler:
    def __init__(self, resolve: Callable[[str], str]):
        self.resolve = resolve
        self.inputs: List[str] = []

    def signal(self, key: str) -> _Node:
        key = self.resolve(key)
        if key not in self.inputs:
            self.inputs.append(key)
        return _Signal(key)

    def compile(self, node: ast.AST) -> _Node:
        if isinstance(node, ast.Expression):
            return self.compile(node.body)
        if isinstance(node, ast.Constant):
            if isinstance(node.value, bool) or not isinstance(node.value, (int, float)):
                raise MathError(f'Unexpected value {node.value!r}; use sig("…") for signal keys')
            return _Constant(node.value)
        if isinstance(node, ast.Name):
            if node.id in _CONSTANTS:
                return _Constant(_CONSTANTS[node.id])
            return self.signal(node.id)
        if isinstance(node, ast.Attribute):
            parts = []
            current: ast.AST = node
            while isinstance(current, ast.Attribute):
                parts.insert(0, current.attr)
                current = current.value
            if not isinstance(current, ast.Name):
                raise MathError('Signals are written Message.Signal')
            return self.signal('.'.join([current.id, *parts]))
        if isinstance(node, ast.BinOp) and type(node.op) in _BINARY:
            return _Apply(_BINARY[type(node.op)], [self.compile(node.left), self.compile(node.right)])
        if isinstance(node, ast.UnaryOp):
            operand = self.compile(node.operand)
            if isinstance(node.op, ast.USub):
                return _Apply(np.negative, [operand])
            if isinstance(node.op, ast.UAdd):
                return operand
            if isinstance(node.op, ast.Not):
                return _Apply(lambda value: (value == 0).astype(float), [operand])
        if isinstance(node, ast.Compare):
            terms = []
            left = node.left
            for operator, right in zip(node.ops, node.comparators, strict=True):
                if type(operator) not in _COMPARE:
                    raise MathError('Unsupported comparison')
                terms.append(_Apply(_COMPARE[type(operator)], [self.compile(left), self.compile(right)]))
                left = right
            return terms[0] if len(terms) == 1 else _Apply(lambda *values: np.logical_and.reduce(values), terms)
        if isinstance(node, ast.BoolOp):
            function = np.logical_and if isinstance(node.op, ast.And) else np.logical_or
            values = [self.compile(value) for value in node.values]
            return _Apply(lambda *arrays: function.reduce([array != 0 for array in arrays]), values)
        if isinstance(node, ast.IfExp):
            return _Apply(
                lambda condition, a, b: np.where(condition != 0, a, b),
                [self.compile(node.test), self.compile(node.body), self.compile(node.orelse)],
            )
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and not node.keywords:
            return self.call(node.func.id, node.args)
        raise MathError(f'Unsupported expression: {ast.unparse(node)}')

    def call(self, name: str, args: List[ast.AST]) -> _Node:
        def expect(count: int) -> None:
            if len(args) != count:
                raise MathError(f'{name} takes {count} argument{"s" if count != 1 else ""}')

        if name == 'sig':
            expect(1)
            if not (isinstance(args[0], ast.Constant) and isinstance(args[0].value, str)):
                raise MathError('sig takes the key of a signal as a text, e.g. sig("1A0[16|8@1+]")')
            return self.signal(args[0].value)
        if name in _FUNCTIONS:
            expect(1)
            return _Apply(_FUNCTIONS[name], [self.compile(args[0])])
        if name in ('min', 'max'):
            expect(2)
            return _Apply(np.fmin if name == 'min' else np.fmax, [self.compile(arg) for arg in args])
        if name == 'clip':
            expect(3)
            return _Apply(np.clip, [self.compile(arg) for arg in args])
        if name == 'where':
            expect(3)
            condition, a, b = (self.compile(arg) for arg in args)
            return _Apply(lambda c, x, y: np.where(c != 0, x, y), [condition, a, b])
        if name == 'der':
            expect(1)
            return _Derivative(self.compile(args[0]))
        if name == 'integ':
            expect(1)
            return _Integral(self.compile(args[0]))
        if name == 'lowpass':
            expect(2)
            return _LowPass(self.compile(args[0]), _number_argument(args[1], name))
        if name == 'avg':
            expect(2)
            return _Average(self.compile(args[0]), int(_number_argument(args[1], name)))
        raise MathError(f'Unknown function {name}')


def resolve_name(name: str) -> str:
    """A reference in an expression as a series key: a bare name is a math channel, the rest (Message.Signal, the
    text of sig("…")) a key as written."""
    return channel_key(name) if _NAME.match(name) else name


def _hold(times: np.ndarray, values: np.ndarray, at: np.ndarray) -> np.ndarray:
    """The values of a series at the times `at`, each the value of the last point at or before it (NaN before the
    first)."""
    if not times.size:
        return np.full(at.size, np.nan)
    index = np.searchsorted(times, at, 'right') - 1
    result = values[np.clip(index, 0, None)].astype(float)
    result[index < 0] = np.nan
    return result


class MathChannel:
    """One derived signal. `resolve` turns a referenced name into a series key (default: unchanged)."""

    def __init__(self, name: str, expression: str, unit: str = '', resolve: Optional[Callable[[str], str]] = None):
        name = name.strip()
        if not _NAME.match(name):
            raise MathError('Name the channel with letters, digits and _, starting with a letter')
        self.name, self.expression, self.unit = name, expression.strip(), unit.strip()
        if not self.expression:
            raise MathError('Enter an expression')
        try:
            tree = ast.parse(self.expression, mode='eval')
        except SyntaxError as e:
            raise MathError(f'Syntax error: {e.msg}') from None
        compiler = _Compiler(resolve or (lambda key: key))
        self._root = compiler.compile(tree)
        self.inputs: List[str] = compiler.inputs
        if self.key in self.inputs:
            raise MathError('A channel cannot use itself')
        self._last_time = -math.inf

    @property
    def key(self) -> str:
        return channel_key(self.name)

    def reset(self) -> None:
        self._root.reset()
        self._last_time = -math.inf

    def evaluate(self, series: Mapping[str, object]) -> Tuple[np.ndarray, np.ndarray]:
        """The channel's new points (times, values) since the last evaluation, from series with `times` and
        `values` arrays (SignalSeries). Inputs missing from `series` count as having no points."""
        arrays = {}
        new_times = []
        for key in self.inputs:
            data = series.get(key)
            times = np.asarray(data.times, float) if data is not None else np.empty(0)
            values = np.asarray(data.values, float) if data is not None else np.empty(0)
            arrays[key] = (times, values)
            first = int(np.searchsorted(times, self._last_time, 'right'))
            new_times.append(times[first:])
        if not self.inputs:
            return np.empty(0), np.empty(0)
        t = np.unique(np.concatenate(new_times))
        if not t.size:
            return t, np.empty(0)
        inputs = {key: _hold(times, values, t) for key, (times, values) in arrays.items()}
        values = np.asarray(self._root.evaluate(t, inputs), float)
        if values.shape != t.shape:
            values = np.broadcast_to(values, t.shape).astype(float)
        self._last_time = float(t[-1])
        return t, values


class MathChannels:
    """The math channels of a connection, fed into its signal tracker as external series (key 'ƒ name')."""

    def __init__(self):
        self.channels: Dict[str, MathChannel] = {}

    def add(self, name: str, expression: str, unit: str = '') -> MathChannel:
        """Add (or replace) a channel; raises MathError for an unusable expression."""
        channel = MathChannel(name, expression, unit, resolve_name)
        self.channels[channel.name] = channel
        return channel

    def remove(self, name: str) -> Optional[MathChannel]:
        return self.channels.pop(name, None)

    def inputs(self) -> Set[str]:
        return {key for channel in self.channels.values() for key in channel.inputs}

    def reset(self) -> None:
        for channel in self.channels.values():
            channel.reset()

    def update(self, tracker) -> bool:
        """Evaluate the new points of every channel into the tracker; True when any channel got points."""
        changed = False
        for channel in self.channels.values():
            tracker.track_external(channel.key, channel.unit)
            times, values = channel.evaluate(tracker.series)
            if times.size:
                tracker.series[channel.key].extend(times, values)
                changed = True
        return changed

    def to_list(self) -> List[Dict[str, str]]:
        return [
            {'name': channel.name, 'expression': channel.expression, 'unit': channel.unit}
            for channel in self.channels.values()
        ]
