"""The keys of the model's lists, read from the router's own YANG modules."""
import hashlib
import json
import re

from lxml import etree
from ncclient.operations import RPCError

from . import core

MONITORING = "urn:ietf:params:xml:ns:yang:ietf-netconf-monitoring"
NEEDS = re.compile(r"""^\s*(?:import|include)\s+["']?([\w.-]+)["']?\s*[{;]""", re.M)
_LISTS = {}


def models_file(session, platform_name):
    """Where the list keys are kept for routers that announce these modules. Junos
    announces none in its hello, so there the list of modules it serves is asked for."""
    announced = "\n".join(sorted(c for c in session.server_capabilities if "module=" in c))
    if not announced:
        reply = session.get(("subtree", f'<netconf-state xmlns="{MONITORING}"><schemas/>'
                                        "</netconf-state>")).data_ele
        announced = "\n".join(sorted(
            f"{schema.findtext(f'{{{MONITORING}}}identifier')} "
            f"{schema.findtext(f'{{{MONITORING}}}version')}"
            for schema in reply.iter(f"{{{MONITORING}}}schema")))
    digest = hashlib.sha256(announced.encode()).hexdigest()[:16]
    path = core.state()
    return path / "netconf-models" / f"{platform_name}-{digest}.json"


def lists(session, platform_name):
    """The keys of the model's lists for this router, or None when --models was not run
    for a router with its modules."""
    path = models_file(session, platform_name)
    if path not in _LISTS:
        try:
            _LISTS[path] = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
    return _LISTS[path]


def list_keys(modules, wanted, local=False):
    """{path of a list: its key leaves} for the configuration in the modules whose name
    `wanted` matches. `modules` is {name: YANG text} and holds what those import too. A
    path is /{namespace}name for every element from the top, as in the router's XML, or
    /name with `local`."""
    from pyang import context, repository

    class Fetched(repository.Repository):
        def get_modules_and_revisions(self, ctx):
            return [(name, None, name) for name in modules]

        def get_module_from_handle(self, handle):
            return handle, "yang", modules[handle]

    ctx = context.Context(Fetched())
    tops = []
    for name in sorted(modules):
        if wanted.search(name) and not re.search(r"^\s*belongs-to\s", modules[name], re.M):
            tops.append(ctx.add_module(name, modules[name]))
    ctx.validate()
    broken = [f"{position}: {tag} {arguments}" for position, tag, arguments in ctx.errors
              if tag in ("SYNTAX_ERROR", "MODULE_NOT_FOUND", "EOF_ERROR")]
    if broken or None in tops:
        raise ValueError("the modules could not be read: " + "; ".join(broken[:5]))
    found = {}

    def walk(node, where):
        for child in getattr(node, "i_children", ()):
            if child.keyword in ("rpc", "notification", "action") or child.i_config is False:
                continue
            if child.keyword in ("choice", "case"):         # not elements of their own
                walk(child, where)
                continue
            module = child.i_module
            if module.keyword == "submodule":   # its namespace is its module's
                module = ctx.get_module(module.search_one("belongs-to").arg)
            namespace = module.search_one("namespace").arg
            here = f"{where}/{child.arg}" if local else f"{where}/{{{namespace}}}{child.arg}"
            if child.keyword == "list":
                key = child.search_one("key")
                found[here] = key.arg.split() if key else []
            walk(child, here)

    for top in tops:
        walk(top, "")
    return found


def schema(session, name):
    """One YANG module from the router. Junos answers get-schema with its own element, so
    the reply is read by hand."""
    ask = etree.Element(f"{{{MONITORING}}}get-schema")
    etree.SubElement(ask, f"{{{MONITORING}}}identifier").text = name
    etree.SubElement(ask, f"{{{MONITORING}}}format").text = "yang"
    reply = etree.fromstring(session.dispatch(ask).xml.encode(), core.PARSER)
    for element in reply.iter():
        if isinstance(element.tag, str) and core.name(element) == "data" and element.text:
            return element.text
    raise ValueError(f"no module {name} in the reply")


def read_models(router):
    """--models: fetch the router's modules, work out the list keys and keep them."""
    _, platform = core.device(router)
    modules, failed = {}, []
    with core.netconf(router) as session:
        target = models_file(session, core.DEVICES[router]["platform"])
        if target.exists():
            print(f"{router}: the list keys for its modules are already in {target}")
            return
        reply = session.get(("subtree", f'<netconf-state xmlns="{MONITORING}"><schemas/>'
                                        "</netconf-state>")).data_ele
        served = {schema.findtext(f"{{{MONITORING}}}identifier")
                  for schema in reply.iter(f"{{{MONITORING}}}schema")}
        todo = sorted(name for name in served if platform["models"].search(name))
        print(f"{router} serves {len(served)} modules; {len(todo)} hold its configuration "
              "model. Fetching them and what they import...", flush=True)
        while todo:
            name = todo.pop()
            if name in modules or name in failed:
                continue
            try:
                modules[name] = schema(session, name)
            except (RPCError, ValueError):
                failed.append(name)
                continue
            todo.extend(need for need in NEEDS.findall(modules[name])
                        if need not in modules and need not in failed)
    if failed:
        print(f"Not served by the router: {', '.join(failed)}")
    print(f"Fetched {len(modules)} modules. Working out the list keys...", flush=True)
    found = list_keys(modules, platform["models"], bool(platform.get("local_paths")))
    target.parent.mkdir(parents=True, exist_ok=True, mode=0o700)
    target.write_text(json.dumps(found))
    print(f"{len(found)} lists, {sum(len(keys) > 1 for keys in found.values())} of them "
          f"with more than one key. Kept in {target}")
