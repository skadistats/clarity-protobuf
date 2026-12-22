#!/usr/bin/env python3
"""
proto_sync.py - Compare upstream SteamDatabase/Protobufs against clarity-protobuf
and generate a structured additive-diff report.

Usage:
    python3 proto_sync.py [--upstream-dir PATH] [--baseline-dir PATH | --no-baseline]
                          [--clarity-dir PATH] [--mapping PATH] [--output PATH]

If --upstream-dir is not given, clones SteamDatabase/Protobufs to a temp directory.
"""

import argparse
import json
import os
import re
import subprocess
import sys
import tempfile
from dataclasses import dataclass, field
from pathlib import Path
from typing import Optional


# ---------------------------------------------------------------------------
# Proto parser
# ---------------------------------------------------------------------------

@dataclass
class EnumValue:
    name: str
    number: int

@dataclass
class Field:
    label: str        # optional, required, repeated, oneof
    type_name: str    # uint32, string, .SomeMessage, etc.
    name: str
    number: int
    options: str = "" # raw text like [default = FOO]

@dataclass
class Message:
    name: str
    fields: dict[int, Field] = field(default_factory=dict)          # number -> Field
    nested_messages: dict[str, "Message"] = field(default_factory=dict)
    nested_enums: dict[str, "Enum"] = field(default_factory=dict)

@dataclass
class Enum:
    name: str
    values: dict[int, EnumValue] = field(default_factory=dict)  # number -> EnumValue
    values_by_name: dict[str, EnumValue] = field(default_factory=dict)

    def names_at(self, number: int) -> list[str]:
        return [v.name for v in self.values_by_name.values() if v.number == number]

@dataclass
class ProtoFile:
    path: str
    messages: dict[str, Message] = field(default_factory=dict)
    enums: dict[str, Enum] = field(default_factory=dict)
    warnings: list[str] = field(default_factory=list)


RE_TOKEN = re.compile(
    r'(?P<comment>//[^\n]*|/\*.*?\*/)'
    r'|(?P<string>"(?:[^"\\\n]|\\.)*"|\'(?:[^\'\\\n]|\\.)*\')'
    r'|(?P<punct>[\[\]{};])'
    r'|(?P<text>[^/"\'\[\]{};]+|.)',
    re.DOTALL)
NUMBER = r'(-?(?:0[xX][0-9a-fA-F]+|\d+))'
RE_ENUM_VALUE = re.compile(rf'(\w+)\s*=\s*{NUMBER}\s*(?:\[.*\])?')
RE_FIELD = re.compile(
    r'(?:(optional|required|repeated)\s+)?'    # label (optional in proto3)
    r'([\w.]+)\s+'                             # type
    rf'(\w+)\s*=\s*{NUMBER}\s*'                # name = number
    r'(\[.*\])?'                               # options
)
RE_MAP_FIELD = re.compile(
    r'map\s*<\s*([\w.]+)\s*,\s*([\w.]+)\s*>\s*'
    rf'(\w+)\s*=\s*{NUMBER}\s*'
    r'(\[.*\])?'
)
RE_IGNORED = re.compile(r'(?:syntax|package|import|option|extensions|reserved)\b.*')
RE_BLOCK = re.compile(r'(message|enum|oneof)\s+(\w+)')
RE_SKIPPED_BLOCK = re.compile(r'(?:extend|service|rpc)\b.*')


def statements(text: str):
    """Yield (statement, terminator, line) without comments. The terminator is
    ';', '{', '}' or '' at the end of the file."""
    buf: list[str] = []
    line, start, brackets, aggregate = 1, None, 0, 0
    for m in RE_TOKEN.finditer(text):
        token = m.group()
        if m.lastgroup == 'comment':
            buf.append(' ')
        else:
            if m.lastgroup == 'punct':
                if token == '[':
                    brackets += 1
                elif token == ']':
                    brackets -= 1
                elif token == '{' and (brackets or aggregate or ''.join(buf).rstrip().endswith('=')):
                    aggregate += 1
                elif token == '}' and aggregate:
                    aggregate -= 1
                elif not brackets and not aggregate:
                    yield ' '.join(''.join(buf).split()), token, start or line
                    buf, start = [], None
                    continue
            if start is None and token.strip():
                start = line + token[:len(token) - len(token.lstrip())].count('\n')
            buf.append(token)
        line += token.count('\n')
    rest = ' '.join(''.join(buf).split())
    if rest:
        yield rest, '', start or line


def parse_proto(text: str, path: str = "") -> ProtoFile:
    """Parse a .proto file into structured representation."""
    pf = ProtoFile(path=path)
    _parse_block(statements(text), pf, None)
    return pf


def _warn(pf: ProtoFile, line: int, text: str):
    pf.warnings.append(f"{pf.path}:{line}: {text}")


def _parse_block(stream, pf: ProtoFile, node, in_oneof: bool = False):
    """Parse the statements of the file (node None), a message, an enum or a oneof."""
    for stmt, end, line in stream:
        if end == '}':
            if stmt:
                _warn(pf, line, stmt)
            if node is not None:
                return
            _warn(pf, line, '}')
        elif end == '{':
            _parse_opening(stream, pf, node, stmt, line)
        elif stmt and not (end == ';' and _parse_statement(node, stmt, in_oneof)):
            _warn(pf, line, stmt)
    if node is not None:
        _warn(pf, 0, f"unterminated block {node.name}")


def _parse_opening(stream, pf: ProtoFile, node, stmt: str, line: int):
    m = RE_BLOCK.fullmatch(stmt)
    kind, name = m.groups() if m else (None, None)
    if kind == 'message' and not isinstance(node, Enum):
        msg = Message(name=name)
        _parse_block(stream, pf, msg)
        (node.nested_messages if node else pf.messages)[name] = msg
    elif kind == 'enum' and not isinstance(node, Enum):
        enum = Enum(name=name)
        _parse_block(stream, pf, enum)
        (node.nested_enums if node else pf.enums)[name] = enum
    elif kind == 'oneof' and isinstance(node, Message):
        _parse_block(stream, pf, node, in_oneof=True)
    else:
        if not RE_SKIPPED_BLOCK.fullmatch(stmt):
            _warn(pf, line, stmt + ' {')
        depth = 1
        for _, end, _ in stream:
            depth += (end == '{') - (end == '}')
            if not depth:
                return


def _number(text: str) -> int:
    return int(text, 16 if 'x' in text.lower() else 10)


def _parse_statement(node, stmt: str, in_oneof: bool) -> bool:
    """Parse one ';'-terminated statement. False if it isn't recognised."""
    if RE_IGNORED.fullmatch(stmt):
        return True
    if isinstance(node, Enum):
        m = RE_ENUM_VALUE.fullmatch(stmt)
        if m:
            ev = EnumValue(name=m.group(1), number=_number(m.group(2)))
            node.values[ev.number] = ev
            node.values_by_name[ev.name] = ev
        return bool(m)
    if node is None:
        return False

    m = RE_MAP_FIELD.fullmatch(stmt)
    if m:
        key_type, value_type, name, number, options = m.groups()
        # we spell maps as the repeated entry message protoc would generate
        entry = ''.join(part[:1].upper() + part[1:] for part in name.split('_')) + "Entry"
        node.nested_messages[entry] = Message(name=entry, fields={
            1: Field("optional", key_type, "key", 1),
            2: Field("optional", value_type, "value", 2),
        })
        f = Field("repeated", entry, name, _number(number), options or "")
    else:
        m = RE_FIELD.fullmatch(stmt)
        if not m:
            return False
        label, type_name, name, number, options = m.groups()
        f = Field("oneof" if in_oneof else label or "", type_name, name, _number(number), options or "")
    node.fields[f.number] = f
    return True


# ---------------------------------------------------------------------------
# Diff engine
# ---------------------------------------------------------------------------

# Every message and enum is addressed by its full dotted path, so nested ones are
# compared exactly like top-level ones.
Scope = dict  # path -> Message | Enum


def flatten(pf: ProtoFile) -> Scope:
    scope: Scope = {}

    def walk(prefix: str, messages: dict, enums: dict):
        for name, enum in enums.items():
            scope[prefix + name] = enum
        for name, msg in messages.items():
            scope[prefix + name] = msg
            walk(prefix + name + ".", msg.nested_messages, msg.nested_enums)

    walk("", pf.messages, pf.enums)
    return scope


def entries(node) -> dict:
    """number -> Field of a message, or number -> EnumValue of an enum."""
    return node.values if isinstance(node, Enum) else node.fields


def signature(f: Field) -> tuple[bool, str]:
    return f.label == "repeated", f.type_name.split('.')[-1]


RE_DEFAULT = re.compile(r'\bdefault\s*=\s*("(?:[^"\\]|\\.)*"|[^,\]\s]+)')


def presence(f: Field) -> tuple[bool, Optional[str]]:
    """(required, default) of a field."""
    m = RE_DEFAULT.search(f.options)
    return f.label == "required", m.group(1) if m else None


def format_presence(f: Field) -> str:
    required, default = presence(f)
    label = "required" if required else "repeated" if f.label == "repeated" else "optional"
    return label if default is None else f"{label} [default = {default}]"


@dataclass
class Variant:
    """One distinct upstream definition of a field or enum value clarity lacks."""
    item: object
    sources: list[str] = field(default_factory=list)
    unknown_type: bool = False

@dataclass
class Missing:
    """A field or enum value clarity lacks, with the upstream sources carrying it."""
    number: int
    variants: list[Variant]
    gap: bool       # upstream already had it at the baseline

@dataclass
class Change:
    """Where upstream sources differ from what we have."""
    ours: str
    theirs: list    # [(definition, [source, ...], note)]

@dataclass
class ScopeDiff:
    path: str
    is_enum: bool
    missing: list[Missing] = field(default_factory=list)
    removed: list = field(default_factory=list)
    type_changes: list[Change] = field(default_factory=list)
    name_changes: list = field(default_factory=list)      # [(number, Change)]
    number_changes: list = field(default_factory=list)    # [(name, Change)]
    presence_changes: list = field(default_factory=list)  # [(Field, Change)]

    @property
    def has_changes(self) -> bool:
        return bool(self.missing or self.removed or self.type_changes)

@dataclass
class FileDiff:
    clarity_path: str
    upstream_sources: list[str]
    scopes: list[ScopeDiff] = field(default_factory=list)
    nested_types: list = field(default_factory=list)  # [(path, Message | Enum)]
    orphans: list[str] = field(default_factory=list)  # our types no source defines

    @property
    def has_changes(self) -> bool:
        return bool(self.nested_types or any(d.has_changes for d in self.scopes))


def find_change(ours, theirs: dict, old: dict, key, fmt) -> Optional[Change]:
    """Compare our value with each source's. `old` has an entry, possibly None,
    for every source that defines the scope at the baseline."""
    changed: dict = {}
    for source, value in theirs.items():
        if key(value) == key(ours):
            continue
        note = ""
        if source in old:
            was = old[source]
            note = ("  // differed at baseline" if was is not None and key(was) == key(value)
                    else "  // changed since baseline")
        text = fmt(value)
        changed.setdefault((text, note), (text, [], note))[1].append(source)
    return Change(fmt(ours), list(changed.values())) if changed else None


def diff_enum_identities(d: ScopeDiff, ours: Enum, upstream: dict, baseline: dict):
    """Numbers whose name changed, and names whose number changed."""
    names = lambda values: ' / '.join(values)
    for number in sorted(ours.values):
        have = ours.names_at(number)
        theirs = {s: found for s, node in upstream.items()
                  if (found := node.names_at(number)) and not set(found) & set(have)}
        old = {s: node.names_at(number) or None for s, node in baseline.items()}
        change = find_change(have, theirs, old, tuple, names)
        if change:
            d.name_changes.append((number, change))

    number_of = lambda node, name: node.values_by_name[name].number if name in node.values_by_name else None
    for name, value in sorted(ours.values_by_name.items(), key=lambda x: x[1].number):
        theirs = {s: n for s, node in upstream.items() if (n := number_of(node, name)) is not None}
        old = {s: number_of(node, name) for s, node in baseline.items()}
        change = find_change(value.number, theirs, old, int, str)
        if change:
            d.number_changes.append((name, change))


def diff_fields(d: ScopeDiff, ours: Message, upstream: dict, baseline: dict):
    """Type, name, label and default differences of the fields we have."""
    for number, have in sorted(ours.fields.items()):
        theirs = {s: node.fields[number] for s, node in upstream.items() if number in node.fields}
        old = {s: node.fields.get(number) for s, node in baseline.items()}
        change = find_change(have, theirs, old, signature, format_entry)
        if change:
            d.type_changes.append(change)
        change = find_change(have, theirs, old, lambda f: f.name, lambda f: f.name)
        if change:
            d.name_changes.append((number, change))
        change = find_change(have, theirs, old, presence, format_presence)
        if change:
            d.presence_changes.append((have, change))


def diff_scope(path: str, ours, upstream: dict, baseline: dict) -> ScopeDiff:
    """Compare one clarity message/enum against its definition in each source."""
    d = ScopeDiff(path=path, is_enum=isinstance(ours, Enum))
    have = entries(ours)
    had = {n for node in baseline.values() for n in entries(node)}

    theirs: dict[int, dict[str, object]] = {}
    for source, node in upstream.items():
        for n, item in entries(node).items():
            theirs.setdefault(n, {})[source] = item

    for n, by_source in sorted(theirs.items()):
        if n in have:
            continue
        if d.is_enum and all(v.name in ours.values_by_name for v in by_source.values()):
            continue
        variants: dict = {}
        for source, item in by_source.items():
            key = item.name if d.is_enum else (item.name, signature(item))
            variants.setdefault(key, Variant(item)).sources.append(source)
        d.missing.append(Missing(n, list(variants.values()), n in had))

    (diff_enum_identities if d.is_enum else diff_fields)(d, ours, upstream, baseline)

    names = {item.name for by_source in theirs.values() for item in by_source.values()}
    d.removed = [item for n, item in sorted(have.items())
                 if n not in theirs and not (d.is_enum and item.name in names)]
    return d


def resolve_type(type_name: str, scope_path: str, known: dict) -> Optional[str]:
    """Resolve a field's type to a path in `known`, following protobuf scoping."""
    if type_name.startswith('.'):
        return type_name[1:] if type_name[1:] in known else None
    parts = scope_path.split('.')
    for depth in range(len(parts), -1, -1):
        candidate = '.'.join(parts[:depth] + [type_name])
        if candidate in known:
            return candidate
    return None


def required_nested_types(scopes: list[ScopeDiff], ours: Scope, known: dict) -> list:
    """Nested types clarity lacks that the missing fields (transitively) refer to."""
    needed: dict = {}
    pending = [(d.path, v.item) for d in scopes if not d.is_enum
               for m in d.missing for v in m.variants]
    while pending:
        scope_path, f = pending.pop()
        path = resolve_type(f.type_name, scope_path, known)
        if not path or path in ours or path in needed or '.' not in path:
            continue
        if path.rsplit('.', 1)[0] not in ours:
            continue
        node = needed[path] = known[path]
        inner = [(path, node)]
        while inner:
            inner_path, msg = inner.pop()
            if isinstance(msg, Message):
                pending.extend((inner_path, x) for x in msg.fields.values())
                inner.extend((f"{inner_path}.{n}", m) for n, m in msg.nested_messages.items())
    return sorted(needed.items())


SCALAR_TYPES = {
    "double", "float", "int32", "int64", "uint32", "uint64", "sint32", "sint64",
    "fixed32", "fixed64", "sfixed32", "sfixed64", "bool", "string", "bytes",
}


def diff_file(clarity_pf: ProtoFile, upstream: dict[str, ProtoFile],
              baseline: dict[str, ProtoFile], visible: Scope) -> FileDiff:
    """Compare one clarity file against the union of its upstream sources.
    `visible` holds every type on the file's include path."""
    fd = FileDiff(clarity_path=clarity_pf.path, upstream_sources=list(upstream))
    ours = flatten(clarity_pf)
    up = {source: flatten(pf) for source, pf in upstream.items()}
    base = {source: flatten(pf) for source, pf in baseline.items()}

    known: dict = {}
    for scope in up.values():
        for path, node in scope.items():
            known.setdefault(path, node)

    for path in known:
        if path in ours:
            fd.scopes.append(diff_scope(path, ours[path],
                                        {s: scope[path] for s, scope in up.items() if path in scope},
                                        {s: scope[path] for s, scope in base.items() if path in scope}))

    fd.orphans = [path for path in ours
                  if path not in known and ('.' not in path or path.rsplit('.', 1)[0] in known)]
    fd.nested_types = required_nested_types(fd.scopes, ours, known)

    reachable = set(visible) | {path for path in known
                                if any(path == n or path.startswith(n + ".") for n, _ in fd.nested_types)}
    for d in fd.scopes:
        if d.is_enum:
            continue
        for m in d.missing:
            for v in m.variants:
                v.unknown_type = (v.item.type_name not in SCALAR_TYPES
                                  and not resolve_type(v.item.type_name, d.path, reachable))
    return fd


# ---------------------------------------------------------------------------
# Report generator
# ---------------------------------------------------------------------------

def format_enum(enum: Enum, indent: str = "  ") -> str:
    """Format an enum definition for the report."""
    lines = [f"{indent}enum {enum.name} {{"]
    for num in sorted(enum.values.keys()):
        ev = enum.values[num]
        lines.append(f"{indent}  {ev.name} = {ev.number};")
    lines.append(f"{indent}}}")
    return '\n'.join(lines)


def format_message(msg: Message, indent: str = "  ") -> str:
    """Format a message definition for the report."""
    lines = [f"{indent}message {msg.name} {{"]
    for ne in msg.nested_enums.values():
        lines.append(format_enum(ne, indent + "  "))
    for nm in msg.nested_messages.values():
        lines.append(format_message(nm, indent + "  "))
    for num in sorted(msg.fields.keys()):
        lines.append(format_field(msg.fields[num], indent + "  "))
    lines.append(f"{indent}}}")
    return '\n'.join(lines)


def format_field(f: Field, indent: str = "    ") -> str:
    label = f"{f.label} " if f.label and f.label != "oneof" else ""
    opts = f" {f.options}" if f.options else ""
    return f"{indent}{label}{f.type_name} {f.name} = {f.number}{opts};"


def format_entry(item) -> str:
    if isinstance(item, EnumValue):
        return f"{item.name} = {item.number};"
    return format_field(item, '').strip()


def format_missing(m: Missing) -> list[str]:
    lines = []
    for v in m.variants:
        notes = []
        if len(m.variants) > 1:
            notes.append(', '.join(v.sources))
        if v.unknown_type:
            notes.append(f"TYPE {v.item.type_name} NOT ON OUR SIDE")
        note = f"  // {'; '.join(notes)}" if notes else ""
        lines.append(f"    + {format_entry(v.item)}{note}")
    if len(m.variants) > 1:
        lines.insert(0, f"    !! sources disagree on number {m.number}:")
    return lines


def format_change(change: Change, subject: str) -> list[str]:
    lines = [f"    ~ {subject}ours: {change.ours}"]
    for definition, sources, note in change.theirs:
        lines.append(f"      {', '.join(sources)}: {definition}{note}")
    return lines


def format_scope(d: ScopeDiff) -> list[str]:
    title = f"{'ENUM' if d.is_enum else 'MESSAGE'} {d.path}"
    noun = "values" if d.is_enum else "fields"
    lines = []
    for gap, heading in ((False, f"new {noun}"),
                         (True, f"PRE-EXISTING GAP, {noun} upstream already had at the baseline")):
        found = [m for m in d.missing if m.gap == gap]
        if found:
            lines.append(f"\n  {title} — {heading}:")
            for m in found:
                lines.extend(format_missing(m))
    if d.type_changes:
        lines.append(f"\n  {title} — TYPE DIFFERS (maintainer decision, do not add):")
        for change in d.type_changes:
            lines.extend(format_change(change, ""))
    if d.removed:
        lines.append(f"\n  {title} — removed upstream (KEEP in clarity!):")
        for item in d.removed:
            lines.append(f"    - {format_entry(item)}  // REMOVED upstream, RETAIN")
    return lines


def banner(*titles: str) -> list[str]:
    return ["=" * 70, *(f"  {t}" for t in titles), "=" * 70]


def format_identities(diffs: list[FileDiff]) -> list[str]:
    lines = []
    for fd in diffs:
        found = []
        for d in fd.scopes:
            kind = "ENUM" if d.is_enum else "MESSAGE"
            alert = "!! MESSAGE ID " if d.path in MESSAGE_ID_ENUMS else ""
            number_word = "number" if d.is_enum else "field"
            if d.name_changes:
                found.append(f"  {kind} {d.path} — {alert}name changed:")
                for number, change in d.name_changes:
                    found.extend(format_change(change, f"{number_word} {number}, "))
            if d.number_changes:
                found.append(f"  {kind} {d.path} — {alert}number changed:")
                for name, change in d.number_changes:
                    found.extend(format_change(change, f"{name}, "))
        if found:
            lines += [f"\n {fd.clarity_path}", *found]
    return lines


def format_presence_changes(diffs: list[FileDiff]) -> list[str]:
    lines = []
    for fd in diffs:
        found = []
        for d in fd.scopes:
            for f, change in d.presence_changes:
                theirs = '; '.join(f"{definition} ({', '.join(sources)}){note}"
                                   for definition, sources, note in change.theirs)
                found.append(f"    {d.path}.{f.name} = {f.number}: ours {change.ours} | {theirs}")
        if found:
            lines += [f"\n {fd.clarity_path}", *found]
    return lines


def format_not_compared(diffs: list[FileDiff], unmapped: list[str], own: dict[str, str],
                        elsewhere) -> list[str]:
    lines = []
    if unmapped:
        lines.append("\n  Our proto files without a mapping.json entry:")
        lines.extend(f"    {path}" for path in unmapped)
    if own:
        lines.append("\n  Clarity's own files, no upstream counterpart:")
        lines.extend(f"    {path} — {note}" for path, note in own.items())
    orphaned = [fd for fd in diffs if fd.orphans]
    if orphaned:
        lines.append("\n  Our messages/enums found in none of their mapped sources:")
        for fd in orphaned:
            names = []
            for path in fd.orphans:
                found = elsewhere(path, fd.upstream_sources)
                names.append(f"{path} (in {', '.join(found)})" if found else path)
            lines.append(f"    {fd.clarity_path}: {', '.join(names)}")
    return lines


def generate_report(diffs: list[FileDiff]) -> str:
    """Generate the additive part of the report from file diffs."""
    sections = []
    changed = [d for d in diffs if d.has_changes]

    if not changed:
        return "No additive changes found. Differences in existing definitions are listed in the sections below."

    additions = sum(len(d.missing) for fd in changed for d in fd.scopes)
    sections.append(f"# Proto Sync Report")
    sections.append(f"# {len(changed)} file(s) with changes, {additions} field(s)/value(s) to add\n")

    for fd in changed:
        lines = banner(fd.clarity_path, f"Sources: {', '.join(fd.upstream_sources)}")

        for d in fd.scopes:
            lines.extend(format_scope(d))

        for path, node in fd.nested_types:
            if any(path.startswith(other + ".") for other, _ in fd.nested_types):
                continue
            parent = path.rsplit('.', 1)[0]
            kind, formatter = ("enum", format_enum) if isinstance(node, Enum) else ("message", format_message)
            lines.append(f"\n  MESSAGE {parent} — new nested {kind}:")
            lines.append(formatter(node, "    "))

        lines.append("")
        sections.append('\n'.join(lines))

    return '\n'.join(sections)


# ---------------------------------------------------------------------------
# CLI / Orchestration
# ---------------------------------------------------------------------------

def clone_upstream(repo: str, target_dir: str, full_history: bool) -> str:
    """Clone upstream repo. The baseline worktree needs the full history."""
    url = f"https://github.com/{repo}.git"
    depth = [] if full_history else ["--depth=1"]
    print(f"Cloning {url} ({'full' if full_history else 'shallow'})...", file=sys.stderr)
    subprocess.run(["git", "clone", *depth, url, target_dir],
                    check=True, capture_output=True)
    return target_dir


def checkout_worktree(repo_dir: str, commit: str, worktree_dir: str) -> str:
    """Create a git worktree at the given commit."""
    subprocess.run(["git", "worktree", "add", "--detach", worktree_dir, commit],
                    cwd=repo_dir, check=True, capture_output=True)
    return worktree_dir


def cleanup_worktree(repo_dir: str, worktree_dir: str):
    """Remove a git worktree."""
    subprocess.run(["git", "worktree", "remove", "--force", worktree_dir],
                    cwd=repo_dir, capture_output=True)


def load_mapping(mapping_path: str) -> tuple[dict, dict]:
    """Load the mapping config."""
    with open(mapping_path) as f:
        data = json.load(f)
    # Filter out metadata keys
    return {k: v for k, v in data.items() if not k.startswith('_')}, data


def resolve_upstream_file(upstream_dir: str, upstream_path: str) -> Optional[str]:
    """Find an upstream proto file. Returns full path or None."""
    full = os.path.join(upstream_dir, upstream_path)
    if os.path.exists(full):
        return full
    return None


def parse_upstream_file(upstream_dir: str, rel_path: str) -> Optional[ProtoFile]:
    """Parse a single upstream proto file, return None if not found."""
    full = resolve_upstream_file(upstream_dir, rel_path)
    if not full:
        return None
    with open(full) as f:
        return parse_proto(f.read(), rel_path)


def detect_upstream_structural_changes(upstream_dir: str, baseline_dir: Optional[str]) -> str:
    """Detect new/removed proto files upstream since baseline.
    Only checks the game directories relevant to clarity (csgo, dota2, deadlock)."""
    if not baseline_dir:
        return ""

    games = ["csgo", "dota2", "deadlock"]
    new_files = []
    removed_files = []

    for game in games:
        current_dir = os.path.join(upstream_dir, game)
        old_dir = os.path.join(baseline_dir, game)

        current_protos = set()
        old_protos = set()

        if os.path.isdir(current_dir):
            current_protos = {f for f in os.listdir(current_dir) if f.endswith('.proto')}
        if os.path.isdir(old_dir):
            old_protos = {f for f in os.listdir(old_dir) if f.endswith('.proto')}

        for f in sorted(current_protos - old_protos):
            new_files.append(f"{game}/{f}")
        for f in sorted(old_protos - current_protos):
            removed_files.append(f"{game}/{f}")

    if not new_files and not removed_files:
        return ""

    lines = [
        "=" * 70,
        "  UPSTREAM STRUCTURAL CHANGES (new/removed proto files)",
        "=" * 70,
        "",
    ]
    if new_files:
        lines.append("  New proto files upstream:")
        for f in new_files:
            lines.append(f"    + {f}")
        lines.append("")
    if removed_files:
        lines.append("  Removed proto files upstream:")
        for f in removed_files:
            lines.append(f"    - {f}")
        lines.append("")
    return '\n'.join(lines)


# ---------------------------------------------------------------------------
# User message resolution: find message definitions for new message IDs
# ---------------------------------------------------------------------------

# Enums of embedded message IDs -> upstream game directories defining their messages
ALL_GAMES = ["dota2", "csgo", "deadlock"]
MESSAGE_ID_ENUMS = {
    "EDotaUserMessages": ["dota2"],
    "ECstrike15UserMessages": ["csgo"],
    "CitadelUserMessageIds": ["deadlock"],
    "CitadelEntityMessageIds": ["deadlock"],
    "ECitadelGameEvents": ["deadlock"],
    "ECsgoGameEvents": ["csgo"],
    "EBaseUserMessages": ALL_GAMES,
    "EBaseEntityMessages": ALL_GAMES,
    "EBaseGameEvents": ALL_GAMES,
    "ETEProtobufIds": ALL_GAMES,
    "NET_Messages": ALL_GAMES,
    "SVC_Messages": ALL_GAMES,
    "CLC_Messages": ALL_GAMES,
}

# Enum value name prefix -> message name prefixes Valve uses for it
USERMSG_ENUM_TO_MSG_PREFIX = {
    "DOTA_UM_": ("CDOTAUserMsg_", "CDOTAUserMessage_"),
    "DOTA_EM_": ("CDOTAEntityMsg_",),
    "CS_UM_": ("CCSUsrMsg_",),
    "k_EUserMsg_": ("CCitadelUserMsg_", "CCitadelUserMessage_"),
    "k_EEntityMsg_": ("CCitadelEntityMsg_",),
    "UM_": ("CUserMessage", "CUserMsg_", "CUserMessage_"),
    "EM_": ("CEntityMessage",),
    "GE_": ("CMsg", "CMsgTE"),
    "TE_": ("CMsgTE",),
    "net_": ("CNETMsg_",),
    "svc_": ("CSVCMsg_",),
    "clc_": ("CCLCMsg_",),
}


def derive_message_name(enum_value_name: str) -> list[str]:
    """Derive possible message class names from an enum value name."""
    for prefix, msg_prefixes in USERMSG_ENUM_TO_MSG_PREFIX.items():
        if enum_value_name.startswith(prefix):
            suffix = enum_value_name[len(prefix):]
            if prefix in ("GE_", "TE_"):
                suffix = suffix.removesuffix("Id")
            return [f"{msg_prefix}{suffix}" for msg_prefix in msg_prefixes]
    return []


def find_message_in_upstream(msg_names: list[str], upstream_dir: str,
                             game_dirs: list[str]) -> Optional[tuple[str, Message]]:
    """Search for a message definition in upstream proto files."""
    for game_dir in game_dirs:
        full_dir = os.path.join(upstream_dir, game_dir)
        if not os.path.isdir(full_dir):
            continue
        for fname in os.listdir(full_dir):
            if not fname.endswith('.proto'):
                continue
            fpath = os.path.join(full_dir, fname)
            with open(fpath) as f:
                text = f.read()
            # Quick check before full parse
            if not any(name in text for name in msg_names):
                continue
            pf = parse_proto(text, f"{game_dir}/{fname}")
            for name in msg_names:
                if name in pf.messages:
                    return f"{game_dir}/{fname}", pf.messages[name]
    return None


def resolve_new_user_messages(all_diffs: list[FileDiff], upstream_dir: str) -> str:
    """For each new message ID enum value, find the corresponding message
    definition upstream and format it for the report."""

    new_ids: list[tuple[str, EnumValue, list[str], bool]] = []  # (enum_name, value, game_dirs, gap)

    for fd in all_diffs:
        for d in fd.scopes:
            if d.path in MESSAGE_ID_ENUMS:
                for m in d.missing:
                    new_ids.append((d.path, m.variants[0].item, MESSAGE_ID_ENUMS[d.path], m.gap))

    if not new_ids:
        return ""

    lines = [
        "=" * 70,
        "  USER MESSAGE DEFINITIONS FOR NEW MESSAGE IDs",
        "  (add these to the corresponding usermessages .proto and EmbeddedPackets.java)",
        "=" * 70,
        "",
    ]

    for enum_name, ev, game_dirs, gap in sorted(new_ids, key=lambda x: (x[0], x[1].number)):
        if gap:
            lines.append("  PRE-EXISTING GAP:")
        candidates = derive_message_name(ev.name)
        if not candidates:
            lines.append(f"  {enum_name}.{ev.name} = {ev.number}")
            lines.append(f"    Could not derive message name")
            lines.append("")
            continue

        result = find_message_in_upstream(candidates, upstream_dir, game_dirs)
        if result:
            source_file, msg = result
            lines.append(f"  {enum_name}.{ev.name} = {ev.number}  (from {source_file})")
            lines.append(format_message(msg))
            lines.append("")
        else:
            lines.append(f"  {enum_name}.{ev.name} = {ev.number}")
            lines.append(f"    Message not found upstream (searched: {', '.join(candidates)})")
            lines.append(f"    → Use null in EmbeddedPackets.java")
            lines.append("")

    return '\n'.join(lines)


LEGACY_DIRS = ("dota/s1/", "cs/csgo/", "shared/s1/")


def load_clarity_protos(clarity_proto_dir: str) -> dict[str, ProtoFile]:
    """Parse all our protos, keyed by their path relative to the proto dir."""
    files = {}
    for path in sorted(Path(clarity_proto_dir).rglob("*.proto")):
        rel = path.relative_to(clarity_proto_dir).as_posix()
        files[rel] = parse_proto(path.read_text(), rel)
    return files


def visible_types(clarity_proto_dir: str, files: dict[str, ProtoFile], rel: str) -> Scope:
    """Every type on the include path protoc gets for this file."""
    with open(os.path.join(clarity_proto_dir, "build.json")) as f:
        builds = {entry["path"]: entry["include"] for entry in json.load(f)}
    own_dir = os.path.dirname(rel)
    dirs = [own_dir, *builds[own_dir]]
    scope: Scope = {}
    for other, pf in files.items():
        if os.path.dirname(other) in dirs:
            scope.update(flatten(pf))
    return scope


def run_sync(clarity_proto_dir: str, upstream_dir: str, mapping_path: str,
             baseline_dir: Optional[str] = None) -> str:
    """Main sync logic. Returns report string.

    Everything clarity lacks in its existing messages and enums is reported. With
    baseline_dir, what upstream already had at the baseline is marked as a gap.
    """
    mapping, meta = load_mapping(mapping_path)
    ours = load_clarity_protos(clarity_proto_dir)
    warnings = [w for pf in ours.values() for w in pf.warnings]

    parsed: dict = {}

    def parse_once(root: str, rel: str) -> Optional[ProtoFile]:
        if (root, rel) not in parsed:
            pf = parsed[root, rel] = parse_upstream_file(root, rel)
            if pf:
                prefix = "baseline " if root == baseline_dir else "upstream "
                warnings.extend(prefix + w for w in pf.warnings)
        return parsed[root, rel]

    def elsewhere(path: str, sources: list[str]) -> list[str]:
        """Other upstream files of the same games which define this type."""
        found = []
        for game in dict.fromkeys(source.split('/')[0] for source in sources):
            for proto in sorted(Path(upstream_dir, game).glob("*.proto")):
                rel = f"{game}/{proto.name}"
                if rel not in sources and path in flatten(parse_once(upstream_dir, rel)):
                    found.append(rel)
        return found

    all_diffs = []
    own = {}

    for clarity_rel, config in sorted(mapping.items()):
        clarity_pf = ours.get(clarity_rel)
        if not clarity_pf:
            print(f"  SKIP {clarity_rel} (file not found in clarity)", file=sys.stderr)
            continue
        if not config["upstream"]:
            own[clarity_rel] = config["note"]
            continue

        upstream = {}
        baseline = {}
        for upstream_rel in config["upstream"]:
            upstream_pf = parse_once(upstream_dir, upstream_rel)
            if not upstream_pf:
                print(f"  SKIP upstream {upstream_rel} (not found)", file=sys.stderr)
                continue
            upstream[upstream_rel] = upstream_pf

            if baseline_dir:
                old_pf = parse_once(baseline_dir, upstream_rel)
                if old_pf:
                    baseline[upstream_rel] = old_pf

        if upstream:
            all_diffs.append(diff_file(clarity_pf, upstream, baseline,
                                       visible_types(clarity_proto_dir, ours, clarity_rel)))

    unmapped = [rel for rel in ours if rel not in mapping and not rel.startswith(LEGACY_DIRS)]

    sections = [
        detect_upstream_structural_changes(upstream_dir, baseline_dir),
        generate_report(all_diffs),
        resolve_new_user_messages(all_diffs, upstream_dir),
    ]
    for titles, lines in (
        (("NAMES AND NUMBERS CHANGED (informational)",
          "Do not rename or renumber on our side without a maintainer decision."),
         format_identities(all_diffs)),
        (("LABEL AND DEFAULT DIFFERENCES (informational, maintainer decision)",),
         format_presence_changes(all_diffs)),
        (("NOT COMPARED (informational)",),
         format_not_compared(all_diffs, unmapped, own, elsewhere)),
        (("PARSER WARNINGS (these statements were not compared)",),
         [f"    {w}" for w in warnings]),
    ):
        if lines:
            sections.append('\n'.join(banner(*titles) + lines) + '\n')

    return '\n\n'.join(section for section in sections if section)


def main():
    parser = argparse.ArgumentParser(description="Proto sync tool for clarity-protobuf")
    parser.add_argument("--clarity-dir", default=None,
                        help="Path to clarity proto dir (default: auto-detect)")
    parser.add_argument("--upstream-dir", default=None,
                        help="Path to local SteamDatabase/Protobufs checkout (HEAD)")
    parser.add_argument("--baseline-dir", default=None,
                        help="Path to old upstream checkout (baseline commit)")
    parser.add_argument("--mapping", default=None,
                        help="Path to mapping.json (default: next to this script)")
    parser.add_argument("--output", "-o", default=None,
                        help="Output file (default: stdout)")
    parser.add_argument("--no-baseline", action="store_true",
                        help="Skip baseline comparison, show all differences")

    args = parser.parse_args()

    # Resolve paths
    script_dir = Path(__file__).parent
    mapping_path = args.mapping or str(script_dir / "mapping.json")
    clarity_dir = args.clarity_dir or str(script_dir.parent.parent / "src" / "main" / "proto")

    if not os.path.isdir(clarity_dir):
        print(f"Error: clarity proto dir not found: {clarity_dir}", file=sys.stderr)
        sys.exit(1)

    _, meta = load_mapping(mapping_path)
    last_synced = meta.get("_last_synced_commit")

    # Clone/resolve upstream HEAD
    if args.upstream_dir:
        upstream_dir = args.upstream_dir
    else:
        tmpdir = tempfile.mkdtemp(prefix="proto-sync-upstream-")
        clone_upstream("SteamDatabase/Protobufs", tmpdir,
                       bool(last_synced) and not args.no_baseline and not args.baseline_dir)
        upstream_dir = tmpdir

    # Resolve baseline
    baseline_dir = None if args.no_baseline else args.baseline_dir
    worktree_dir = None
    if not baseline_dir and last_synced and not args.no_baseline:
        worktree_dir = tempfile.mkdtemp(prefix="proto-sync-baseline-")
        try:
            print(f"Creating baseline worktree at {last_synced[:10]}...", file=sys.stderr)
            checkout_worktree(upstream_dir, last_synced, worktree_dir)
            baseline_dir = worktree_dir
        except subprocess.CalledProcessError:
            print(f"  WARNING: Could not checkout baseline {last_synced}, "
                  f"showing all differences", file=sys.stderr)
            baseline_dir = None
            worktree_dir = None

    print(f"Clarity protos:  {clarity_dir}", file=sys.stderr)
    print(f"Upstream (HEAD): {upstream_dir}", file=sys.stderr)
    if baseline_dir:
        print(f"Baseline (old):  {baseline_dir}", file=sys.stderr)
    else:
        print(f"Baseline: none (showing all differences)", file=sys.stderr)
    print(file=sys.stderr)

    report = run_sync(clarity_dir, upstream_dir, mapping_path, baseline_dir)

    # Cleanup worktree
    if worktree_dir:
        cleanup_worktree(upstream_dir, worktree_dir)

    if args.output:
        with open(args.output, 'w') as f:
            f.write(report)
        print(f"Report written to {args.output}", file=sys.stderr)
    else:
        print(report)


if __name__ == "__main__":
    main()
