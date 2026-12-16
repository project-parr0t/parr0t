"""Read-only, bounded MZ loader and display-consumer binding primitives.

Only loader-reachable scripts and engine database files are readable. Dynamic
routes remain explicit dependencies; a diagnostic/control literal is not text.
"""
from __future__ import annotations

import hashlib
import json
import re
from pathlib import Path, PurePosixPath

from .adapter import js_tokens, js_decode, pointer, json_spans, js_scan, audit_js, validate_mz_core_script

MAX_BYTES = 16 * 1024 * 1024
DB_NAMES = {'Actors.json', 'Classes.json', 'Skills.json', 'Items.json', 'Weapons.json',
            'Armors.json', 'Enemies.json', 'States.json', 'System.json',
            'CommonEvents.json', 'Troops.json', 'MapInfos.json'}


def digest(raw):
    return hashlib.sha256(raw).hexdigest()


def encode(value):
    return (json.dumps(value, ensure_ascii=False, sort_keys=True, indent=2) + '\n').encode('utf-8')


def fingerprint(value):
    return digest(encode(value))


def relative(value):
    if not isinstance(value, str) or not value or '\\' in value or ':' in value:
        raise ValueError('invalid loader relative path')
    p = PurePosixPath(value)
    if p.is_absolute() or '..' in p.parts or p.as_posix() != value:
        raise ValueError('loader path escapes root')
    return Path(*p.parts)


class Reader:
    def __init__(self, root, prefix, index, originals=None, replacements=None):
        self.root, self.prefix, self.index = root, prefix, index
        self.bindings, self.cache, self.pending = [], {}, []
        self.originals = originals or {}
        self.replacements = replacements or {}
        self.recovered, self.unavailable = [], set()

    def read(self, name):
        rel = (self.prefix + '/' if self.prefix else '') + name
        path = self.root / relative(rel)
        if path.resolve() != path or not path.is_relative_to(self.root):
            raise ValueError('noncanonical source file')
        if name in self.cache:
            return self.cache[name]
        original = self.originals.get((self.index, rel))
        if not path.is_file():
            if original:
                self.unavailable.add(rel)
            self.dependency(name, 'bound-source-missing')
            return None
        with path.open('rb') as stream:
            raw = stream.read(MAX_BYTES + 1)
        if len(raw) > MAX_BYTES:
            if original:
                self.unavailable.add(rel)
            self.dependency(name, 'bound-source-exceeds-size-limit')
            return None
        observed = digest(raw)
        if original and original != observed:
            previous_path = name if name in self.replacements else rel
            entry = self.replacements.get(previous_path)
            if not entry or entry['sha256'] != observed:
                self.unavailable.add(rel)
                self.dependency(name, 'original-source-bytes-unavailable')
                return None
            backup_rel = ((self.prefix + '/') if self.prefix and previous_path == name else '') + entry['backup_path']
            backup = self.root / relative(backup_rel)
            if backup.resolve() != backup or not backup.is_relative_to(self.root) or not backup.is_file():
                self.unavailable.add(rel)
                self.dependency(name, 'original-source-bytes-unavailable')
                return None
            with backup.open('rb') as stream:
                raw = stream.read(MAX_BYTES + 1)
            if len(raw) > MAX_BYTES or digest(raw) != original:
                self.unavailable.add(rel)
                self.dependency(name, 'original-source-bytes-unavailable')
                return None
            self.recovered.append({'source_root_index': self.index, 'relative_path': rel,
                                   'backup_relative_path': backup_rel, 'sha256': original,
                                   'installed_sha256': observed})
            observed = original
        text = raw.decode('utf-8-sig')
        self.bindings.append({'source_root_index': self.index, 'relative_path': rel, 'sha256': observed})
        self.cache[name] = text
        return text

    def dependency(self, file, reason, location=''):
        item = {'source_root_index': self.index, 'file': (self.prefix + '/' if self.prefix else '') + file,
                'location': location, 'reason': reason}
        if item not in self.pending:
            self.pending.append(item)


def body(source, qualified):
    """Find a real lexical function assignment, excluding comments/strings."""
    tokens = js_tokens(source)
    wanted = [t.group() for t in js_tokens(qualified)]
    for i in range(len(tokens) - len(wanted)):
        if [t.group() for t in tokens[i:i + len(wanted)]] != wanted:
            continue
        j = i + len(wanted)
        if [t.group() for t in tokens[j:j + 3]] != ['=', 'function', '(']:
            continue
        while j < len(tokens) and tokens[j].group() != '{':
            j += 1
        if j == len(tokens):
            continue
        end = closing_brace(tokens, j)
        if end is not None:
            return ''.join(t.group() for t in tokens[j + 1:end])
    return ''


def closing_brace(tokens, start):
    depth = 0
    for index in range(start, len(tokens)):
        value = tokens[index].group()
        depth += (value == '{') - (value == '}')
        if depth == 0:
            return index
    return None


def main_script_registry(source):
    prototype = body(source, 'Main.prototype.loadMainScripts')
    if 'this._scripts' in prototype and 'script.src=' in prototype:
        return '_scripts'
    tokens = js_tokens(source)
    for start in range(len(tokens) - 2):
        if [token.group() for token in tokens[start:start + 3]] != ['class', 'Main', '{']:
            continue
        end = closing_brace(tokens, start + 2)
        if end is None:
            return None
        depth = 1
        for index in range(start + 3, end):
            value = tokens[index].group()
            if (depth == 1 and value == 'loadMainScripts' and
                    [token.group() for token in tokens[index + 1:index + 4]] == ['(', ')', '{']):
                close = closing_brace(tokens, index + 3)
                if close is not None:
                    method = ''.join(token.group() for token in tokens[index + 4:close])
                    if 'ofscriptUrls)' in method and 'script.src=' in method:
                        return 'scriptUrls'
            depth += (value == '{') - (value == '}')
    return None


def validate_commands(reader):
    source = reader.read('js/rmmz_objects.js') or ''
    checks = {
        101: ('$gameMessage.setSpeakerName(params[4])', '$gameMessage.add(this.currentCommand().parameters[0])', '401'),
        102: ('this.setupChoices(params)',),
        105: ('$gameMessage.add(this.currentCommand().parameters[0])', '405'),
        320: ('.setName(params[1])',), 324: ('.setNickname(params[1])',),
        325: ('.setProfile(params[1])',), 355: ('eval(script)', '655'),
        357: ('PluginManager.callCommand(',),
    }
    valid = set()
    for code, fragments in checks.items():
        value = body(source, 'Game_Interpreter.prototype.command' + str(code))
        if value and all(fragment in value for fragment in fragments):
            valid.add(code)
        else:
            reader.dependency('js/rmmz_objects.js', 'unresolved-interpreter-command-binding', 'command' + str(code))
    choices = body(source, 'Game_Interpreter.prototype.setupChoices')
    if 'params[0]' not in choices or '$gameMessage.setChoices(' not in choices:
        valid.discard(102)
        reader.dependency('js/rmmz_objects.js', 'unresolved-choice-binding', 'setupChoices')
    return valid


def runtime_binding(reader, scripts):
    main = reader.read('js/main.js') if 'js/main.js' in scripts else ''
    if not main_script_registry(main or ''):
        reader.dependency('js/main.js', 'unresolved-active-main-loader')
    managers = (reader.read('js/rmmz_managers.js') or '') if 'js/rmmz_managers.js' in scripts else ''
    valid = validate_commands(reader) if 'js/rmmz_objects.js' in scripts else set()
    db = body(managers, 'DataManager.loadDatabase')
    if 'this._databaseFiles' not in db or 'this.loadDataFile(' not in db:
        reader.dependency('js/rmmz_managers.js', 'unresolved-database-loader')
    loader = body(managers, 'DataManager.loadDataFile')
    if 'data/' not in loader or 'src' not in loader:
        reader.dependency('js/rmmz_managers.js', 'unresolved-data-directory-binding')
    maps = body(managers, 'DataManager.loadMapData')
    if 'Map%1.json' not in maps or 'this.loadDataFile(' not in maps:
        reader.dependency('js/rmmz_managers.js', 'unresolved-map-loader')
    required = {'js/rmmz_core.js', 'js/rmmz_managers.js', 'js/rmmz_objects.js',
                'js/rmmz_scenes.js', 'js/rmmz_sprites.js', 'js/rmmz_windows.js', 'js/plugins.js'}
    for missing in sorted(required - set(scripts)):
        reader.dependency(missing, 'engine-script-not-bound-to-active-loader')
    core = (reader.read('js/rmmz_core.js') or '') if 'js/rmmz_core.js' in scripts else ''
    if not validate_mz_core_script(core, require_name=True):
        reader.dependency('js/rmmz_core.js', 'engine-identity-unverified')
    return valid


def plugin_paths(reader):
    source = reader.read('js/plugins.js')
    if source is None:
        return []
    match = re.search(r'\$plugins\s*=\s*(\[[\s\S]*\])\s*;', source)
    if not match:
        reader.dependency('js/plugins.js', 'unresolved-plugin-list')
        return []
    try:
        plugins = json.loads(match.group(1))
    except ValueError:
        reader.dependency('js/plugins.js', 'dynamic-plugin-list')
        return []
    managers = reader.read('js/rmmz_managers.js') or ''
    setup = body(managers, 'PluginManager.setup')
    load = body(managers, 'PluginManager.loadScript')
    if 'plugin.status' not in setup or 'this.loadScript(' not in setup or 'js/plugins/' not in load:
        reader.dependency('js/plugins.js', 'unresolved-plugin-loader')
    result = []
    for plugin in plugins:
        if not isinstance(plugin, dict) or type(plugin.get('status')) is not bool:
            reader.dependency('js/plugins.js', 'invalid-plugin-entry')
            continue
        if plugin['status']:
            name = plugin.get('name', '')
            relative(name + '.js')
            result.append('js/plugins/' + name + '.js')
    return result


def command_allowed(context, valid):
    return {'event:speaker': 101, 'event:401': 101, 'event:405': 105,
            'event:choice': 102, 'event:320': 320, 'event:324': 324,
            'event:325': 325}.get(context) in valid


def window_receiver_tokens(tokens):
    """Track lexical this ownership, not a Window name elsewhere in the file."""
    values = [token.group() for token in tokens]
    pairs, parents, stack = {}, {}, []
    for i, value in enumerate(values):
        parents[i] = stack[-1] if stack else None
        if value in ('(', '{', '['):
            stack.append(i)
        elif value in (')', '}', ']') and stack:
            start = stack.pop()
            pairs[start] = i
            pairs[i] = start
    classes, functions = set(), {}
    for i, value in enumerate(values):
        if (value == 'class' and i + 4 < len(values) and values[i + 2] == 'extends'
                and re.fullmatch(r'Window_[\w$]+', values[i + 3]) and values[i + 4] == '{'):
            classes.add(i + 4)
        if value != 'function':
            continue
        opening = i + 1
        if opening < len(values) and values[opening] != '(':
            opening += 1
        end = pairs.get(opening)
        if end is None or end + 1 >= len(values) or values[end + 1] != '{':
            continue
        prefix = values[max(0, i - 6):i]
        functions[end + 1] = bool(len(prefix) == 6 and re.fullmatch(r'Window_[\w$]+', prefix[0])
                                  and prefix[1:4] == ['.', 'prototype', '.'] and prefix[5] == '=')
    for opening, value in enumerate(values):
        if value != '(' or opening == 0:
            continue
        end = pairs.get(opening)
        if end is None or end + 1 >= len(values) or values[end + 1] != '{' or end + 1 in functions:
            continue
        name = values[opening - 1]
        if name in {'if', 'for', 'while', 'switch', 'catch', 'with'}:
            continue
        if re.fullmatch(r'[\w$]+', name) or name.startswith(('"', "'")) or name == ']':
            functions[end + 1] = (parents.get(end + 1) in classes
                                   and (opening < 2 or values[opening - 2] != 'static'))
    owners, scopes = [], [False]
    for i, value in enumerate(values):
        owners.append(scopes[-1])
        if value == '{':
            scopes.append(functions.get(i, scopes[-1]))
        elif value == '}' and len(scopes) > 1:
            scopes.pop()
    return owners


def script_rows(source, independent=False):
    """Bind message/window receivers; unproven actor aliases stay pending."""
    candidates = audit_js(source) if independent else js_scan(source)[0]
    tokens = js_tokens(source)
    by_start = {t.start(): i for i, t in enumerate(tokens)}
    owners = window_receiver_tokens(tokens)
    result = []
    for row in candidates:
        i = by_start[row['start']]
        method = tokens[i - 2].group()
        receiver = tokens[i - 4].group() if i >= 4 else ''
        allowed = method == 'add' and receiver == '$gameMessage'
        # Actor aliases need a producer proof, not a variable name or a nearby
        # $gameActors token from an unrelated expression.
        allowed |= method in ('drawText', 'drawTextEx') and receiver == 'this' and owners[i]
        if allowed:
            result.append({**row, 'context': 'javascript:' + method})
    return result


def script_dependencies(reader, name, source, rows):
    # Dynamic sinks, plugin callbacks/parameters, eval and script injection cannot
    # establish value-only eligibility. Keep their exact source locations pending.
    _, pending = js_scan(source)
    for item in pending:
        reader.dependency(name, item['reason'], item['location'])
    for token in js_tokens(source):
        if token.group() in ('eval', 'loadScript', 'createElement', 'fetch', 'require', 'import'):
            reader.dependency(name, 'unresolved-runtime-script-route', 'js:' + str(token.start()))
    accepted = {r['location'] for r in rows}
    for row in js_scan(source)[0]:
        if row['location'] not in accepted:
            reader.dependency(name, 'unverified-display-receiver', row['location'])


def embedded_scripts(reader, name, document, lists, valid, independent=False):
    result = []
    for base, commands in lists:
        i = 0
        while i < len(commands):
            command = commands[i]
            code, args = command.get('code'), command.get('parameters', [])
            if code == 355 and args and 355 in valid:
                chunks, owners = [args[0]], [i]
                j = i + 1
                while j < len(commands) and commands[j].get('code') == 655:
                    chunks.append(commands[j]['parameters'][0]); owners.append(j); j += 1
                source = '\n'.join(chunks)
                rows = script_rows(source, independent)
                for row in rows:
                    offset, owner = row['start'], 0
                    while owner < len(chunks) - 1 and offset >= len(chunks[owner]) + 1:
                        offset -= len(chunks[owner]) + 1; owner += 1
                    end = offset + row['end'] - row['start']
                    if end > len(chunks[owner]):
                        if reader is not None:
                            reader.dependency(name, 'cross-command-display-literal', pointer(base + [owners[owner]]))
                        continue
                    path = base + [owners[owner], 'parameters', 0]
                    location = pointer(path) + '#js:' + str(offset)
                    result.append({**row, 'location': location, 'context': 'event-script:' + row['context'],
                                   'owner_path': path, 'script_start': offset, 'script_end': end})
                if reader is not None:
                    script_dependencies(reader, name, source, rows)
                i = j
                continue
            if reader is not None and code in (355, 655, 356, 357):
                reader.dependency(name, 'unresolved-event-script-or-plugin-route', pointer(base + [i]))
            i += 1
    return result
