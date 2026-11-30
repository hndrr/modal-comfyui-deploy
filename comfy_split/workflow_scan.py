"""Static inspection of saved ComfyUI graphs and executable API prompts."""
import re

# Inspect class identifiers and executable input slots, never prompt or note text.
INTERPRETER = re.compile(
    r"(?:exec(?:ute)?|run)(?:python|shell|bash|powershell|systemcommand|commandline|javascript|code)"
    r"|(?:python|shell|bash|powershell|javascript)(?:code|exec|interpreter|script|command|runner)"
    r"|shellcommand|oscommand"
)
CODE_INPUTS = {"python_code", "python_script", "shell_command", "bash_command", "powershell_command",
               "javascript_code", "exec_command"}
EDITOR_NODES = {"Note", "MarkdownNote", "PrimitiveNode", "Reroute"}


def inspect_graph(graph, *, editor=False):
    """Return all referenced types and the subgraph IDs defined by the workflow."""
    if not isinstance(graph, dict):
        raise ValueError("Expected a workflow JSON object")
    types, subgraphs = set(), set()
    pending = [graph]
    count = 0
    while pending:
        item = pending.pop()
        if editor and isinstance(item.get("nodes"), list):
            nodes = item["nodes"]
            definitions = item.get("definitions", {})
            if not isinstance(definitions, dict):
                raise ValueError("Invalid workflow definitions")
            children = definitions.get("subgraphs", [])
            if not isinstance(children, list):
                raise ValueError("Invalid workflow subgraphs")
            for sub in children:
                if not isinstance(sub, dict) or not isinstance(sub.get("id"), str):
                    raise ValueError("Invalid workflow subgraph")
                subgraphs.add(sub["id"])
                pending.append(sub)
            ui = True
        else:
            nodes = item.values()
            ui = False
        count += len(nodes) + 1
        if count > 8192:
            raise ValueError("Workflow exceeds the graph inspection limit")
        for node in nodes:
            if not isinstance(node, dict):
                raise ValueError("Invalid workflow node")
            name = node.get("type" if ui else "class_type")
            if not isinstance(name, str) or name in {"", ".", ".."} or len(name) > 256:
                raise ValueError("Invalid workflow node type")
            inputs = node.get("inputs", [] if ui else {})
            if ui and isinstance(inputs, list):
                keys = [v.get("name") for v in inputs if isinstance(v, dict)]
            elif isinstance(inputs, dict):
                keys = inputs.keys()
            else:
                raise ValueError("Invalid workflow inputs")
            if INTERPRETER.search(re.sub(r"[^a-z0-9]", "", name.lower())) or CODE_INPUTS.intersection(keys):
                raise ValueError(f"Workflow scan: {name} exposes a code or command execution input")
            types.add(name)
    return types, subgraphs


def check_declared_inputs(types, definitions):
    # Editor JSON stores widget values positionally. Inspect the class schema
    # so omitting the optional UI input descriptors cannot hide a code widget.
    for name in types:
        spec = definitions.get(name, {}).get("input", {})
        if any(CODE_INPUTS.intersection(spec.get(section, {})) for section in ("required", "optional")):
            raise ValueError(f"Workflow scan: {name} exposes a code or command execution input")
