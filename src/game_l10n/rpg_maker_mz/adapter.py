"""Read-only MZ 1.8.0 display extraction and lossless value patches.

Shared MV database/event layout follows the pinned reference's field whitelist.
MZ adds event speaker names (101/4) and structured plugin commands (357).
Unknown plugin arguments and dynamic display expressions remain dependencies;
this adapter never promotes a raw script, note or plugin container to text.
"""
from __future__ import annotations

import argparse
import hashlib
import json
import re
from pathlib import Path

EXPECTED_ENGINE_VERSION = '1.8.0'

DATABASE_FIELDS = {
    'Actors.json': ('name', 'nickname', 'profile'),
    'Classes.json': ('name',), 'Skills.json': ('name', 'description', 'message1', 'message2'),
    'Items.json': ('name', 'description'), 'Weapons.json': ('name', 'description'),
    'Armors.json': ('name', 'description'), 'Enemies.json': ('name',),
    'States.json': ('name', 'message1', 'message2', 'message3', 'message4'),
}
SYSTEM_ARRAYS = ('armorTypes', 'elements', 'equipTypes', 'skillTypes', 'weaponTypes')
CONTROL = re.compile(r'\\(?:[A-Za-z]+(?:\[[^\]\r\n]*\])?|[.!|^><{}$\\])|%(?:\d+\$)?[-+#0]*\d*(?:\.\d+)?[diouxXeEfFgGcrsa%]|%\d+|\{\{[^{}]*\}\}|\{[A-Za-z_][A-Za-z0-9_.:-]*\}|</?[A-Za-z][^<>\r\n]*?>')
JSON_STRING = re.compile(r'"(?:\\.|[^"\\])*"', re.S)
JS_TOKEN = re.compile(
    r'\s+|//[^\n]*|/\*[\s\S]*?\*/'
    r'|"(?:\\[\s\S]|[^"\\])*"|\'(?:\\[\s\S]|[^\'\\])*\'|`(?:\\[\s\S]|[^`\\])*`'
    r'|===|!==|>>>=|<<=|>>=|>>>|<<|>>|=>|&&=|&&|\|\|=|\|\||\?\?=|\?\?|\*\*=|\*\*'
    r'|==|!=|<=|>=|\+=|-=|\*=|/=|%=|&=|\|=|\^=|\+\+|--|\.\.\.|\?\.'
    r'|[A-Za-z_$][\w$]*|\d+(?:\.\d+)?|[^\s]'
)
SINKS = {'add', 'setName', 'setNickname', 'setProfile', 'drawText', 'drawTextEx'}
JS_REGEX = re.compile(r'/(?:\\.|\[(?:\\.|[^\]\\\r\n])*\]|[^/\\[\r\n])+/[a-z]*')
_REGEX_PREV_TOKENS = frozenset({
    '=', '(', '[', '{', ',', ':', ';', '!', '?', '~',
    '+', '-', '*', '/', '%', '<', '>', '&', '|', '^',
    '=>', '&&', '||', '??', '==', '!=', '===', '!==',
    '<=', '>=', '+=', '-=', '*=', '/=', '%=', '**=', '**',
    '&&=', '||=', '??=', '<<', '>>', '>>>', '<<=', '>>=', '>>>=',
    '&=', '|=', '^=', '...', '?.',
    'return', 'throw', 'case', 'default', 'delete', 'void', 'typeof',
    'in', 'instanceof', 'new', 'await', 'yield', 'else', 'do',
})
_STMT_PAREN_KEYWORDS = frozenset({'if', 'while', 'for', 'with'})
_BLOCK_BRACE_PREV = frozenset({';', ')', '}', 'else', 'do', 'try', 'finally', '=>'})


def _is_display_text(value):
    return isinstance(value, str) and bool(CONTROL.sub('', value).strip())


def validate_mz_core_script(core_text, *, require_name=False):
    """Validate RPGMAKER_NAME and RPGMAKER_VERSION major/minor when declared in rmmz_core.js."""
    name_match = re.search(r'''Utils\.RPGMAKER_NAME\s*=\s*(['"])([^'"]+)\1''', core_text)
    if require_name and name_match is None:
        return False
    if name_match is not None and name_match.group(2) != 'MZ':
        return False
    ver_match = re.search(r'''Utils\.RPGMAKER_VERSION\s*=\s*(['"])([^'"]+)\1''', core_text)
    if ver_match is not None and ver_match.group(2).split('.')[:2] != EXPECTED_ENGINE_VERSION.split('.')[:2]:
        return False
    return True


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def pointer(parts):
    return '/' + '/'.join(str(p).replace('~', '~0').replace('/', '~1') for p in parts)


def json_spans(source):
    """Parse JSON independently of display rules, retaining literal byte ranges."""
    strings = {}
    index = 1 if source.startswith('\ufeff') else 0
    decoder = json.JSONDecoder()

    def space():
        nonlocal index
        while index < len(source) and source[index].isspace():
            index += 1

    def parse(path):
        nonlocal index
        space()
        start = index
        char = source[index]
        if char == '"':
            match = JSON_STRING.match(source, index)
            if match is None:
                raise ValueError('invalid JSON string')
            index = match.end()
            value = json.loads(match.group())
            strings[tuple(path)] = (start, index, value)
            return value
        if char == '{':
            index += 1
            result = {}
            space()
            if source[index] != '}':
                while True:
                    space()
                    match = JSON_STRING.match(source, index)
                    if match is None:
                        raise ValueError('invalid JSON key')
                    key = json.loads(match.group())
                    if key in result:
                        raise ValueError('duplicate JSON key')
                    index = match.end()
                    space()
                    if source[index] != ':':
                        raise ValueError('missing colon')
                    index += 1
                    result[key] = parse(path + [key])
                    space()
                    if source[index] != ',':
                        break
                    index += 1
            if source[index] != '}':
                raise ValueError('missing object close')
            index += 1
            return result
        if char == '[':
            index += 1
            result = []
            space()
            if source[index] != ']':
                while True:
                    result.append(parse(path + [len(result)]))
                    space()
                    if source[index] != ',':
                        break
                    index += 1
            if source[index] != ']':
                raise ValueError('missing array close')
            index += 1
            return result
        value, index = decoder.raw_decode(source, index)
        return value

    document = parse([])
    space()
    if index != len(source):
        raise ValueError('trailing JSON content')
    return document, strings


def command_lists(document, name):
    if re.fullmatch(r'Map\d+\.json', name):
        for event_index, event in enumerate(document.get('events', [])):
            if isinstance(event, dict):
                for page_index, page in enumerate(event.get('pages', [])):
                    yield ['events', event_index, 'pages', page_index, 'list'], page.get('list', [])
    elif name in ('CommonEvents.json', 'Troops.json'):
        for index, row in enumerate(document):
            if isinstance(row, dict):
                if name == 'CommonEvents.json':
                    yield [index, 'list'], row.get('list', [])
                else:
                    for page_index, page in enumerate(row.get('pages', [])):
                        yield [index, 'pages', page_index, 'list'], page.get('list', [])


def event_display_contexts(document, name):
    """Qualify only static, named MZ message blocks with exact local ownership."""
    contexts = {}
    for owner_path, commands in command_lists(document, name):
        owner = document
        for component in owner_path[:-1]:
            owner = owner[component]
        for index, command in enumerate(commands):
            if not isinstance(command, dict) or command.get('code') != 101 or command.get('indent') != 0:
                continue
            parameters = command.get('parameters', [])
            if (not isinstance(parameters, list) or len(parameters) != 5
                    or not isinstance(parameters[4], str) or not parameters[4].strip()):
                continue
            speaker = parameters[4]
            if CONTROL.search(speaker):
                continue
            lines = []
            cursor = index + 1
            while cursor < len(commands):
                line = commands[cursor]
                if not isinstance(line, dict) or line.get('code') != 401 or line.get('indent') != 0:
                    break
                values = line.get('parameters', [])
                if not isinstance(values, list) or len(values) != 1 or not isinstance(values[0], str):
                    lines = []
                    break
                lines.append(values[0])
                cursor += 1
            if len(lines) < 2 or any(not text or CONTROL.search(text) for text in lines):
                continue
            scope = digest(json.dumps([name, owner_path, {k: v for k, v in owner.items() if k != 'list'},
                                       index, parameters, lines], ensure_ascii=False, sort_keys=True))
            for offset, text in enumerate(lines):
                contexts[tuple([*owner_path, index + 1 + offset, 'parameters', 0])] = {
                    'schema': 'parr0t.mz-message-context.v1', 'engine_version': '1.8.0',
                    'owner_scope': scope, 'speaker': speaker,
                    'previous': lines[offset - 1] if offset else '',
                    'next': lines[offset + 1] if offset + 1 < len(lines) else '',
                }
    return contexts


def primary_json(document, name):
    eligible = {}
    dependencies = []

    def add(path, context):
        eligible[tuple(path)] = context

    if name in DATABASE_FIELDS:
        for index, row in enumerate(document):
            if isinstance(row, dict):
                for field in DATABASE_FIELDS[name]:
                    add([index, field], 'database:' + field)
    elif name == 'System.json':
        for field in ('gameTitle', 'currencyUnit'):
            add([field], 'system:' + field)
        for field in SYSTEM_ARRAYS:
            for index, _ in enumerate(document.get(field, [])):
                add([field, index], 'system:' + field)
        terms = document.get('terms', {})
        for field in ('basic', 'commands', 'params'):
            for index, _ in enumerate(terms.get(field, [])):
                add(['terms', field, index], 'term:' + field)
        for key in terms.get('messages', {}):
            add(['terms', 'messages', key], 'term:messages')
    elif re.fullmatch(r'Map\d+\.json', name):
        add(['displayName'], 'map:displayName')
    for base, commands in command_lists(document, name):
        expected = None
        for index, command in enumerate(commands):
            code = command.get('code')
            indent = command.get('indent', 0)
            args = command.get('parameters', [])
            path = base + [index, 'parameters']
            if code in (401, 405):
                if (code, indent) == expected:
                    if args:
                        add(path + [0], 'event:' + str(code))
                else:
                    expected = None
                continue
            expected_code = {101: 401, 105: 405}.get(code)
            expected = (expected_code, indent) if expected_code is not None else None
            if code == 101 and len(args) > 4:
                add(path + [4], 'event:speaker')
            elif code == 102 and args and isinstance(args[0], list):
                for choice in range(len(args[0])):
                    add(path + [0, choice], 'event:choice')
            elif code in (320, 324, 325) and len(args) > 1:
                add(path + [1], 'event:' + str(code))
            elif (code == 357 and len(args) == 4 and isinstance(args[0], str) and isinstance(args[3], dict)
                  and [args[0].rsplit('/', 1)[-1], args[1]] in (['DarkPlasma_TextLog', 'insertTextLog'], ['NUUN_SaveScreen', 'SetAnyName'])):
                field = 'text' if args[0].rsplit('/', 1)[-1] == 'DarkPlasma_TextLog' else 'AnyName'
                if isinstance(args[3].get(field), str):
                    add(path + [3, field], 'event:plugin-text')
                dependencies.append({'location': pointer(base + [index]), 'reason': 'script-or-plugin-display-review'})
            elif code in (355, 655, 356, 357):
                dependencies.append({'location': pointer(base + [index]), 'reason': 'script-or-plugin-display-review'})
    return eligible, dependencies


def audit_json(document, name, spans):
    """Location-first audit; does not consume the primary candidate list."""
    result = []
    continuations = {}
    for path in spans:
        selected = False
        if name in DATABASE_FIELDS:
            selected = len(path) == 2 and isinstance(path[0], int) and path[1] in DATABASE_FIELDS[name]
        elif name == 'System.json':
            selected = path in [('gameTitle',), ('currencyUnit',)]
            selected |= len(path) == 2 and path[0] in SYSTEM_ARRAYS and isinstance(path[1], int)
            selected |= len(path) == 3 and path[0] == 'terms' and ((path[1] in ('basic', 'commands', 'params') and isinstance(path[2], int)) or path[1] == 'messages')
        if re.fullmatch(r'Map\d+\.json', name) and path == ('displayName',):
            selected = True
        if 'parameters' in path:
            parameter_index = path.index('parameters')
            command_path = path[:parameter_index]
            valid_owner = (name == 'CommonEvents.json' and len(command_path) == 3 and command_path[1] == 'list') or (name == 'Troops.json' and len(command_path) == 5 and command_path[1] == 'pages' and command_path[3] == 'list') or (re.fullmatch(r'Map\d+\.json', name) and len(command_path) == 6 and command_path[0] == 'events' and command_path[2] == 'pages' and command_path[4] == 'list')
            if valid_owner:
                command = document
                for part in command_path:
                    command = command[part]
                tail = path[parameter_index + 1:]
                code = command.get('code')
                selected = (code in (401, 405) and tail == (0,)) or (code == 101 and tail == (4,)) or (code in (320, 324, 325) and tail == (1,)) or (code == 102 and len(tail) == 2 and tail[0] == 0 and isinstance(tail[1], int))
                if selected and code in (401, 405):
                    commands = document
                    for part in command_path[:-1]:
                        commands = commands[part]
                    key = id(commands)
                    if key not in continuations:
                        positions = set()
                        for start, header in enumerate(commands):
                            following = {101: 401, 105: 405}.get(header.get('code'))
                            if following is None:
                                continue
                            header_indent = header.get('indent', 0)
                            cursor = start + 1
                            while (cursor < len(commands)
                                   and commands[cursor].get('code') == following
                                   and commands[cursor].get('indent', 0) == header_indent):
                                positions.add(cursor)
                                cursor += 1
                        continuations[key] = positions
                    selected = command_path[-1] in continuations[key]
                if code == 357 and len(command.get('parameters', [])) == 4:
                    args = command['parameters']
                    plugin = args[0].rpartition('/')[2] if isinstance(args[0], str) else None
                    selected = ((plugin == 'DarkPlasma_TextLog' and args[1] == 'insertTextLog' and tail == (3, 'text'))
                                or (plugin == 'NUUN_SaveScreen' and args[1] == 'SetAnyName' and tail == (3, 'AnyName')))
        if selected and _is_display_text(spans[path][2]):
            result.append(pointer(path))
    return result


def js_decode(raw):
    if raw[0] == '"':
        try:
            return json.loads(raw)
        except ValueError:
            pass
    if raw[0] == '`' and '${' in raw:
        raise ValueError('dynamic template')
    content = raw[1:-1]
    escapes = {'n': '\n', 'r': '\r', 't': '\t', 'b': '\b', 'f': '\f', 'v': '\v', '0': '\0'}
    def decode(match):
        value = match.group()[1:]
        if value.startswith('u{'):
            return chr(int(value[2:-1], 16))
        if value.startswith(('u', 'x')):
            return chr(int(value[1:], 16))
        return escapes.get(value, '' if value in ('\n', '\r\n') else value)
    return re.sub(r'\\(?:u\{[0-9a-fA-F]+\}|u[0-9a-fA-F]{4}|x[0-9a-fA-F]{2}|\r\n|[\s\S])', decode, content)


def encode_js_literal(value, quote):
    """Encode a JavaScript string literal while preserving its original delimiter."""
    if quote == '"':
        return (
            json.dumps(value, ensure_ascii=False)
            .replace('\u2028', '\\u2028')
            .replace('\u2029', '\\u2029')
        )
    if quote not in ("'", '`'):
        raise ValueError('invalid JavaScript string delimiter')
    escapes = {
        '\\': '\\\\',
        quote: '\\' + quote,
        '\r': '\\r',
        '\n': '\\n',
        '\t': '\\t',
        '\b': '\\b',
        '\f': '\\f',
        '\v': '\\v',
        '\u2028': '\\u2028',
        '\u2029': '\\u2029',
    }
    encoded = []
    for index, character in enumerate(value):
        if character in escapes:
            encoded.append(escapes[character])
        elif quote == '`' and character == '$' and index + 1 < len(value) and value[index + 1] == '{':
            encoded.append('\\$')
        elif ord(character) < 0x20:
            encoded.append(f'\\x{ord(character):02x}')
        else:
            encoded.append(character)
    return quote + ''.join(encoded) + quote


def js_tokens(source):
    tokens = []
    delimiters = []
    closed_allows_regex = False
    cursor = 0
    while cursor < len(source):
        match = JS_TOKEN.match(source, cursor)
        if match is None:
            raise ValueError('invalid JavaScript token')
        text = match.group()
        if text in ('/', '/=') and (not tokens or tokens[-1].group() in _REGEX_PREV_TOKENS or closed_allows_regex):
            literal = JS_REGEX.match(source, cursor)
            if literal:
                match, text = literal, literal.group()
        cursor = match.end()
        if not text.isspace() and not text.startswith(('//', '/*')):
            prev = tokens[-1].group() if tokens else None
            if text == '(':
                delimiters.append(('(', prev in _STMT_PAREN_KEYWORDS))
                closed_allows_regex = False
            elif text == '[':
                delimiters.append(('[', False))
                closed_allows_regex = False
            elif text == '{':
                delimiters.append(('{', prev is None or prev in _BLOCK_BRACE_PREV))
                closed_allows_regex = False
            elif text in (')', ']', '}'):
                expected = {'(': ')', '[': ']', '{': '}'}
                if delimiters and expected[delimiters[-1][0]] == text:
                    _, closed_allows_regex = delimiters.pop()
                else:
                    closed_allows_regex = False
            else:
                closed_allows_regex = False
            tokens.append(match)
    return tokens


def js_scan(source):
    tokens = js_tokens(source)
    displays, dependencies = [], []
    for index in range(len(tokens)):
        method = tokens[index].group()
        if method not in SINKS or index < 2 or index + 2 >= len(tokens) or tokens[index - 1].group() != '.' or tokens[index + 1].group() != '(':
            continue
        receiver = tokens[index - 2].group()
        if method == 'add' and receiver != '$gameMessage':
            continue
        argument = tokens[index + 2]
        raw = argument.group()
        delimiter = tokens[index + 3].group() if index + 3 < len(tokens) else ''
        location = 'js:' + str(tokens[index].start())
        if raw[0] in ('"', "'", '`') and delimiter in (',', ')'):
            try:
                value = js_decode(raw)
            except ValueError:
                dependencies.append({'location': location, 'reason': 'dynamic-display-expression'})
                continue
            if _is_display_text(value):
                displays.append({'location': 'js:' + str(argument.start()), 'source': value, 'context': 'javascript:' + method, 'start': argument.start(), 'end': argument.end()})
        else:
            dependencies.append({'location': location, 'reason': 'dynamic-display-expression'})
    # Plugin registration and parameter access need an engine/plugin-specific consumer proof.
    for index, token in enumerate(tokens):
        if token.group() in ('registerCommand', 'parameters') and index > 1 and tokens[index - 2].group() == 'PluginManager':
            dependencies.append({'location': 'js:' + str(token.start()), 'reason': 'plugin-display-review'})
    return displays, dependencies


def audit_js(source):
    """Regex-based consumer audit checked against lexical token boundaries."""
    tokens = js_tokens(source)
    by_start = {token.start(): index for index, token in enumerate(tokens)}
    rows = []
    for call in re.finditer(r'([A-Za-z_$][\w$]*)\s*\.\s*(add|setName|setNickname|setProfile|drawTextEx|drawText)\s*\(', source):
        index = by_start.get(call.start())
        if index is None or index + 4 >= len(tokens):
            continue
        receiver, dot, method, opening, argument = tokens[index:index + 5]
        if dot.group() != '.' or opening.group() != '(' or method.group() != call.group(2):
            continue
        if method.group() == 'add' and receiver.group() != '$gameMessage':
            continue
        if argument.group()[0] not in ('"', "'", '`') or index + 5 >= len(tokens) or tokens[index + 5].group() not in (',', ')'):
            continue
        try:
            value = js_decode(argument.group())
        except ValueError:
            continue
        if _is_display_text(value):
            rows.append({'location': 'js:' + str(argument.start()), 'source': value, 'start': argument.start(), 'end': argument.end()})
    return rows

def plugin_value_rows(source, independent=False):
    """Discover physical parameter values, never entire encoded containers.

    The bound reconciler supplies handler evidence. Nested literal span chains
    permit value-only application without changing sibling keys or operands.
    """
    match = re.search(r'\$plugins\s*=\s*', source)
    if not match:
        return []
    start = match.end()
    while start < len(source) and source[start].isspace():
        start += 1
    document, size = json.JSONDecoder().raw_decode(source[start:])
    if not isinstance(document, list) or source[start + size:].strip() != ';':
        return []
    _, spans = json_spans(source[start:start + size])
    selected = []
    if independent:
        # Audit physical occurrences first, then inspect each occurrence's owner.
        for path in spans:
            if len(path) == 3 and path[1] == 'parameters':
                owner = document[path[0]]
                if isinstance(owner, dict) and owner.get('status') is True:
                    selected.append((path, owner.get('name')))
    else:
        # Primary discovery starts from active owners and their named fields.
        for i, owner in enumerate(document):
            if not isinstance(owner, dict) or owner.get('status') is not True:
                continue
            for key in owner.get('parameters', {}):
                path = (i, 'parameters', key)
                if path in spans:
                    selected.append((path, owner.get('name')))
    result = []
    for path, plugin in selected:
        a, b, value = spans[path]
        outer = (start + a, start + b)
        location = 'js:' + str(outer[0])
        key = path[-1]
        if plugin == 'DarkPlasma_TextLog' and key in ('choiceFormat', 'choiceCancelText', 'logSplitter'):
            if _is_display_text(value):
                result.append({'location': location, 'source': value, 'start': outer[0], 'end': outer[1],
                               'context': 'javascript:plugin-parameter', 'plugin': plugin, 'parameter': key})
        elif plugin == 'TorigoyaMZ_CommonMenu' and key == 'baseItems':
            array, array_spans = json_spans(value)
            if not isinstance(array, list):
                raise ValueError('menu items are not an array')
            candidates = list(array_spans) if independent else [(i,) for i in range(len(array))]
            for item_path in candidates:
                if len(item_path) != 1:
                    continue
                i = item_path[0]
                if not isinstance(array[i], str):
                    raise ValueError('menu item is not encoded JSON')
                item, item_spans = json_spans(array[i])
                if not isinstance(item, dict) or not isinstance(item.get('name', ''), str):
                    raise ValueError('invalid menu name')
                if not _is_display_text(item.get('name', '')):
                    continue
                leaf = item_spans['name',]
                container = array_spans[i,]
                result.append({'location': location + '#json:/' + str(i) + '#json:/name',
                    'source': item['name'], 'start': outer[0], 'end': outer[1],
                    'layers': [outer, container[:2], leaf[:2]],
                    'context': 'javascript:plugin-menu-name', 'plugin': plugin, 'parameter': key})
    return result


def _encoded_string_patch(literal, edits, *, js_literal=False):
    """Keep original JSON escapes outside selected decoded-content spans."""
    content = json.loads(literal)
    offsets, cursor = [1], 1
    while cursor < len(literal) - 1:
        if literal[cursor] == '\\':
            size = 6 if literal[cursor + 1] == 'u' else 2
            if (size == 6 and 0xD800 <= int(literal[cursor + 2:cursor + 6], 16) <= 0xDBFF
                    and literal[cursor + 6:cursor + 8] == '\\u'
                    and 0xDC00 <= int(literal[cursor + 8:cursor + 12], 16) <= 0xDFFF):
                size = 12
            cursor += size
        else:
            cursor += 1
        offsets.append(cursor)
    groups = {}
    for layers, value in edits:
        groups.setdefault(tuple(layers[0]), []).append((layers, value))
    pieces, cursor = [], 0
    for (start, end), group in sorted(groups.items()):
        if start < cursor:
            raise ValueError('overlapping encoded value slots')
        relative = [([(0, end - start), *layers[1:]], value) for layers, value in group]
        new = _nested_value_patch(content[start:end], relative, js_literal=js_literal)
        pieces.extend((literal[offsets[cursor]:offsets[start]], json.dumps(new, ensure_ascii=False)[1:-1]))
        cursor = end
    pieces.append(literal[offsets[cursor]:-1])
    return '"' + ''.join(pieces) + '"'


def _nested_value_patch(source, edits, *, js_literal=False):
    """Patch disjoint leaves before encoding their containing JSON strings."""
    groups = {}
    for layers, value in edits:
        groups.setdefault(tuple(layers[0]), []).append((layers[1:], value))
    result, cursor = [], 0
    for (start, end), children in sorted(groups.items()):
        if start < cursor:
            raise ValueError('overlapping value slots')
        if any(not layers for layers, _ in children):
            if len(children) != 1 or children[0][0]:
                raise ValueError('conflicting value slots')
            if js_literal:
                encoded = encode_js_literal(children[0][1], source[start])
            else:
                encoded = json.dumps(children[0][1], ensure_ascii=False)
        else:
            encoded = _encoded_string_patch(source[start:end], children, js_literal=js_literal)
        result.extend((source[cursor:start], encoded))
        cursor = end
    result.append(source[cursor:])
    return ''.join(result)



def extract(name, source, independent=False):
    if name.endswith('.js'):
        from .display_source import script_rows
        targets = script_rows(source, independent)
        pending = []
        if not independent:
            candidates, pending = js_scan(source)
            accepted = {row['location'] for row in targets}
            pending += [{'location': row['location'], 'reason': 'unverified-display-receiver'}
                        for row in candidates if row['location'] not in accepted]
        if Path(name).name == 'plugins.js':
            targets += plugin_value_rows(source, independent)
        return sorted(targets, key=lambda row: row['start']), pending
    document, spans = json_spans(source)
    from .display_source import embedded_scripts
    scripts = embedded_scripts(None, name, document, command_lists(document, name), {355}, independent)
    for row in scripts:
        start, end, _ = spans[tuple(row['owner_path'])]
        row['layers'] = [(start, end), (row['script_start'], row['script_end'])]
        row['start'], row['end'] = start, end
    contexts = {pointer(path): context for path, context in event_display_contexts(document, name).items()}
    if independent:
        locations = set(audit_json(document, name, spans))
        targets = [{'location': pointer(path), 'source': value, 'start': start, 'end': end} for path, (start, end, value) in spans.items() if pointer(path) in locations]
        for row in targets:
            context = contexts.get(row['location'])
            if context is not None:
                row['bound_context'] = context
        return sorted(targets + scripts, key=lambda row: (row['start'], row.get('script_start', 0))), []
    eligible, pending = primary_json(document, name)
    targets = [{'location': pointer(path), 'source': value, 'context': eligible[path], 'start': start, 'end': end} for path, (start, end, value) in spans.items() if path in eligible and _is_display_text(value)]
    for row in targets:
        context = contexts.get(row['location'])
        if context is not None:
            row['bound_context'] = context
    return sorted(targets + scripts, key=lambda row: (row['start'], row.get('script_start', 0))), pending


def _is_js_literal_row(name, row):
    context = row.get('context', '')
    if context.startswith('event-script:'):
        return True
    return name.endswith('.js') and context not in ('javascript:plugin-parameter', 'javascript:plugin-menu-name')


def apply_values(name, source, changes):
    targets, _ = extract(name, source)
    by_location = {row['location']: row for row in targets}
    if set(changes) - set(by_location):
        raise ValueError('replacement is not an eligible display target')
    edits = []
    for row in targets:
        if row['location'] not in changes:
            continue
        value = changes[row['location']]
        if not isinstance(value, str) or CONTROL.findall(value) != CONTROL.findall(row['source']):
            raise ValueError('protected control sequence changed')
        edits.append((row.get('layers', [(row['start'], row['end'])]), value, _is_js_literal_row(name, row)))
    # Journal outer literals so restoration remains byte-for-byte when several
    # independently discovered leaves share an encoded JSON container.
    grouped = {}
    for layers, value, is_js in edits:
        grouped.setdefault(tuple(layers[0]), []).append((layers, value, is_js))
    journal, result, cursor, shift = [], [], 0, 0
    for (start, end), group in sorted(grouped.items()):
        if start < cursor:
            raise ValueError('overlapping replacement slots')
        old = source[start:end]
        js_flags = {is_js for _, _, is_js in group}
        if len(js_flags) != 1:
            raise ValueError('conflicting literal encoding mode')
        relative_edits = [([(0, len(old)), *layers[1:]], value) for layers, value, _ in group]
        new = _nested_value_patch(old, relative_edits, js_literal=next(iter(js_flags)))
        result.extend((source[cursor:start], new))
        journal.append({'start': start + shift, 'old': old, 'new': new})
        shift += len(new) - len(old)
        cursor = end
    result.append(source[cursor:])
    patched = ''.join(result)
    return patched, {'before': digest(source), 'after': digest(patched), 'edits': journal}


def restore_values(patched, journal):
    if digest(patched) != journal['after']:
        raise ValueError('modified patched source')
    cursor = 0
    parts = []
    for edit in journal['edits']:
        start = edit['start']
        if start < cursor or not patched.startswith(edit['new'], start):
            raise ValueError('patch literal mismatch')
        parts.extend((patched[cursor:start], edit['old']))
        cursor = start + len(edit['new'])
    parts.append(patched[cursor:])
    restored = ''.join(parts)
    if digest(restored) != journal['before']:
        raise ValueError('restoration mismatch')
    return restored


def _find_sibling_core_script(source: Path) -> Path | None:
    resolved = source.resolve()
    parent = resolved.parent
    if parent.name == 'data':
        candidate = parent.parent / 'js' / 'rmmz_core.js'
    elif parent.name == 'js':
        candidate = parent / 'rmmz_core.js'
    elif parent.name == 'plugins' and parent.parent.name == 'js':
        candidate = parent.parent / 'rmmz_core.js'
    else:
        return None
    return candidate if candidate.is_file() else None


def unpack(source, target, *, workspace: Path | None = None):
    """Extract one supported file to an ordered display-value manifest."""
    if not source.is_file() or source.suffix not in ('.json', '.js'):
        raise ValueError('unpack accepts one JSON or JavaScript file; directory discovery belongs to isolated inventory workers')
    if target.resolve() == source.resolve():
        raise ValueError('source is read-only')
    if workspace is not None and not target.resolve().is_relative_to(workspace.resolve()):
        raise ValueError('output must be inside the private workspace')
    core_script = _find_sibling_core_script(source)
    if core_script is not None and not validate_mz_core_script(core_script.read_bytes().decode('utf-8-sig')):
        raise ValueError('incompatible RPG Maker MZ core version')
    text = source.read_bytes().decode('utf-8')
    rows, pending = extract(source.name, text)
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps({'schema': 'parr0t.mz-value-manifest.v1', 'engine': 'rpg-maker-mz', 'version': '1.8.0', 'file': source.name, 'source_sha256': digest(text), 'source': text, 'targets': rows, 'pending_display_dependencies': pending}, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


def pack(manifest, output, *, workspace: Path | None = None):
    """Apply exact-location replacement values into a private output file only."""
    value = json.loads(manifest.read_text('utf-8'))
    if value.get('schema') != 'parr0t.mz-value-manifest.v1' or digest(value['source']) != value['source_sha256']:
        raise ValueError('invalid source binding')
    if output.resolve() == manifest.resolve() or (
        workspace is not None and not output.resolve().is_relative_to(workspace.resolve())
    ):
        raise ValueError('output must be a distinct private workspace path')
    if value.get('render_projections'):
        raise ValueError('render_projections require workspace renderer binding')
    patched, journal = apply_values(value['file'], value['source'], value['replacements'])
    output.parent.mkdir(parents=True, exist_ok=True)
    output.write_bytes(patched.encode('utf-8'))
    output.with_name(output.name + '.journal.json').write_text(json.dumps(journal, ensure_ascii=False, indent=2) + '\n', encoding='utf-8')


if __name__ == '__main__':
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('action', choices=('unpack', 'pack'))
    parser.add_argument('input', type=Path)
    parser.add_argument('output', type=Path)
    parser.add_argument('--workspace', type=Path, default=None)
    args = parser.parse_args()
    (unpack if args.action == 'unpack' else pack)(args.input, args.output, workspace=args.workspace)
