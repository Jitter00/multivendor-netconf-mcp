"""The change list: what differs between two configurations, one line per leaf."""
from lxml import etree

from . import core


def entry_key(element):
    """The text of an entry's first leaf: its list key, when it is a list entry."""
    if len(element) and not len(element[0]) and (element[0].text or "").strip():
        return element[0].text.strip()
    return None


def written(text, also=""):
    """Text as one piece of a change line: a backslash, anything that is not printable (a
    line break among them) and the characters of `also` are written as escapes, so that a
    key or a value cannot read as a second line or as more of the path."""
    return "".join(
        "\\" + ch if ch == "\\" or ch in also
        else ch if ch.isprintable()
        else f"\\u{ord(ch):04x}" for ch in text)


def _c14n(element):
    return etree.tostring(element, method="c14n")


def _pairs(before, after):
    """Entries of a list before and after, paired for comparison. Entries are told apart by
    their first leaf. Where several share it (a list with more than one key, such as a
    static route's prefix and mask), entries that are the same on both sides are dropped
    and every other one is reported whole, as removed or as added."""
    if len(before) <= 1 and len(after) <= 1:
        return [(before[0] if before else None, after[0] if after else None)]
    left = [_c14n(element) for element in after]
    gone = []
    for element in before:
        text = _c14n(element)
        if text in left:
            left.remove(text)
        else:
            gone.append(element)
    kept = [_c14n(element) for element in before]
    new = []
    for element in after:
        text = _c14n(element)
        if text in kept:
            kept.remove(text)
        else:
            new.append(element)
    return [(element, None) for element in gone] + [(None, element) for element in new]


def _label(name, entry, keys):
    """How a list entry is written: its name, and its keys in brackets. `keys` names the
    key leaves where the model is known; None means the first leaf is taken for the key."""
    if keys is None:
        values = [entry_key(entry)]
    else:
        leaves = {core.name(child): (child.text or "").strip() for child in entry if not len(child)}
        values = [leaves.get(key) for key in keys]
    if not values or None in values:
        return name, None
    key = ",".join(values)
    return f"{name}[{written(key, ']')}]", key


def compare(old, new, path, out, lists=None, where="", key_leaf=core.KEY_LEAF, local=False,
            plain=None):
    """`lists` holds the keys of every list in the model, by the path of its element (see
    read_models), and `where` is the path of the element being compared. `plain` matches the
    names of elements that are never list entries, whatever their first leaf."""
    tags = []
    for parent in (old, new):
        for child in (parent if parent is not None else ()):
            if child.tag not in tags:
                tags.append(child.tag)
    for tag in tags:
        olds = [c for c in old if c.tag == tag] if old is not None else []
        news = [c for c in new if c.tag == tag] if new is not None else []
        name = core.name((olds or news)[0])
        here = f"{where}/{name if local else tag}"
        keys = lists.get(here) if lists is not None else None
        if keys is None and all(not len(c) for c in olds + news):     # a leaf or a leaf-list
            before = [(c.text or "").strip() for c in olds]
            after = [(c.text or "").strip() for c in news]
            for sign, values, others in (("-", before, after), ("+", after, before)):
                for value in values:
                    if value not in others:
                        out.append(" ".join([sign, *path, name])
                                   + (f" = {written(value)}" if value else ""))
            continue
        # Where the model does not say (it is not known, or does not hold this element): a
        # list when it has several entries, or a first leaf that is named as keys are.
        keyed = (keys is not None or len(olds) > 1 or len(news) > 1
                 or any(len(c) and key_leaf.search(core.name(c[0])) for c in olds + news)
                 and not (plain and plain.search(name)))
        was, now = {}, {}
        for entries, by_label in ((olds, was), (news, now)):
            for entry in entries:
                label = _label(name, entry, keys)[0] if keyed else name
                by_label.setdefault(label, []).append(entry)
        for label in [*was, *(k for k in now if k not in was)]:
            for before, after in _pairs(was.get(label, []), now.get(label, [])):
                for sign, element in (("-", before), ("+", after)):
                    whole = before is None or after is None
                    if element is not None and not len(element) and whole:
                        out.append(" ".join([sign, *path, label]))
                compare(before, after, [*path, label], out, lists, here, key_leaf, local, plain)


def _flags(root):
    """Junos marks a statement as switched off or protected with an attribute
    (inactive="inactive"). Written here as part of the configuration, so that it shows in
    a comparison: a leaf's value gains the word, anything else an empty element of that name."""
    for element in list(root.iter()):
        for name in [name for name in element.attrib if not name.startswith("{")]:
            if not len(element) and (element.text or "").strip():
                element.text = f"{element.text.strip()} ({name})"
            else:
                etree.SubElement(element, f"{{{etree.QName(element).namespace}}}{name}")


def changes(running_xml, candidate_xml, platform, lists=None):
    """What differs between two <get-config> replies, one line per leaf, removals first
    within each place: `+ interface GigabitEthernet[2] description = to xe2`."""
    out = []
    old, new = (core.parse(text, "the router's reply") for text in (running_xml, candidate_xml))
    if platform.get("junos"):
        _flags(old)
        _flags(new)
    tags = []
    for reply in (old, new):
        for top in reply:
            if platform["tops"].match(top.tag) and top.tag not in tags:
                tags.append(top.tag)
    for tag in tags:
        path = [etree.QName(tag).localname] if platform["named"] else []
        local = bool(platform.get("local_paths"))
        compare(old.find(tag), new.find(tag), path, out, lists,
                 f"/{etree.QName(tag).localname if local else tag}",
                 platform.get("key_leaf", core.KEY_LEAF), local, platform.get("plain"))
    return out
