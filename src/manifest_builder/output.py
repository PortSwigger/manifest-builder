# SPDX-License-Identifier: MIT
# SPDX-FileCopyrightText: The manifest-builder contributors
"""YAML serialization and manifest file writing.

Config blocks hand finished Kubernetes documents to :func:`write_documents`
or :func:`write_manifests`, which route each object to the namespace or
``cluster`` directory under the output root.
"""

import hashlib
import io
import json
import logging
import re
import threading
from functools import cache
from pathlib import Path
from typing import Any

import yaml

from manifest_builder.k8s import is_cluster_scoped, load_crd_scopes

try:
    from manifest_builder import _fastyaml
except ImportError:  # pragma: no cover - only when built without the extension
    _fastyaml = None

logger = logging.getLogger(__name__)

YAML_LOADER: type[yaml.SafeLoader] = getattr(yaml, "CSafeLoader", yaml.SafeLoader)
YAML_DUMPER: type[yaml.Dumper] = getattr(yaml, "CDumper", yaml.Dumper)

# Leave 16 KiB for metadata added by Argo CD and serialization differences.
CRD_CLIENT_SIDE_APPLY_BUDGET = 240 * 1024
LAST_APPLIED_ANNOTATION = "kubectl.kubernetes.io/last-applied-configuration"
ARGO_SYNC_OPTIONS_ANNOTATION = "argocd.argoproj.io/sync-options"
MANIFEST_ID_ANNOTATION = "noa.re/manifest-id"


#: Paths written during the current run, so that a later call writing to one of them
#: is caught rather than silently replacing the earlier object. A config may write in
#: several calls, such as a helm release's chart followed by its extra resources, so
#: the check cannot be local to one call.
_written_paths: set[Path] = set()
_written_paths_lock = threading.Lock()


def reset_written_paths() -> None:
    """Forget the paths written earlier. Called at the start of a run."""
    with _written_paths_lock:
        _written_paths.clear()


NUMBER_LIKE = re.compile(r"[-+]?[0-9][0-9_]*(\.[0-9_]*)?([eE][-+]?[0-9]+)?")

#: The strings go-yaml reads as booleans when they are bare: YAML 1.1's bool
#: values. PyYAML's resolver leaves out y, Y, n and N, so it writes those bare.
#: Keep in step with GO_YAML_BOOLS in rust/src/dump.rs.
GO_YAML_BOOLS = frozenset(
    {
        *("y", "Y", "yes", "Yes", "YES", "n", "N", "no", "No", "NO"),
        *("true", "True", "TRUE", "false", "False", "FALSE"),
        *("on", "On", "ON", "off", "Off", "OFF"),
    }
)


def _literal_str_representer(dumper: yaml.Dumper, data: str) -> yaml.Node:
    """Represent multi-line strings using literal block scalar (|-) syntax.

    A string is quoted whenever some other parser could read the bare form as
    a number. PyYAML omits the quotes when *its own* resolver reads the bare
    form back as a string, which is a weaker guarantee than these manifests
    need: go-yaml, which Kubernetes parses with, resolves an AWS account id
    like 032445865269 as a float, because the 8 and 9 rule out octal and its
    float parser accepts the leading zero. The API server then rejects it
    against a string-typed field.

    Strings go-yaml reads as booleans are quoted for the same reason: a
    Grafana query's refId of N reached the API server as false.
    """
    if "\n" in data:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="|")
    if NUMBER_LIKE.fullmatch(data) or data in GO_YAML_BOOLS:
        return dumper.represent_scalar("tag:yaml.org,2002:str", data, style="'")
    return dumper.represent_scalar("tag:yaml.org,2002:str", data)


# Register the custom representer for multi-line strings.
yaml.add_representer(str, _literal_str_representer, Dumper=YAML_DUMPER)


class _ReadableDumper(yaml.Dumper):
    """Keep literal blocks even when their lines have trailing spaces.

    libyaml refuses block style for these strings. PyYAML's Python emitter
    can write them losslessly once its conservative style check is relaxed.
    Control characters still require quoted, escaped output.
    """

    def analyze_scalar(self, scalar: str) -> Any:
        analysis = super().analyze_scalar(scalar)
        if "\n" in scalar and not analysis.allow_block:
            without_trailing_spaces = re.sub(r" +(?=\n|$)", "", scalar)
            analysis.allow_block = (
                super().analyze_scalar(without_trailing_spaces).allow_block
            )
        return analysis


_ReadableDumper.add_representer(str, _literal_str_representer)


@cache
def _warn_native_yaml_unavailable() -> None:
    """Say once per process that all YAML goes through PyYAML."""
    logger.warning(
        "manifest-builder was built without its native YAML extension; "
        "loading and dumping YAML with PyYAML, which is slower"
    )


def _describe_documents(docs: list[Any]) -> str:
    """Name the objects in ``docs`` for a log message, as far as they say."""
    names = []
    for doc in docs:
        if isinstance(doc, dict):
            metadata = doc.get("metadata")
            name = metadata.get("name") if isinstance(metadata, dict) else None
            names.append(f"{doc.get('kind', 'object')}/{name or '?'}")
        else:
            names.append(type(doc).__name__)
    return ", ".join(names) or "no documents"


def load_all_yaml(content: str) -> list[Any]:
    """Parse a multi-document YAML string, dropping empty documents.

    The native loader handles the YAML that manifests are made of and hands
    anything else, such as merge keys, timestamps and syntax errors, back to
    PyYAML. It reads the same documents as PyYAML apart from a few YAML 1.2
    whitespace corner cases described in the README.
    """
    if _fastyaml is None:
        _warn_native_yaml_unavailable()
    else:
        try:
            return [doc for doc in _fastyaml.load_all(content) if doc]
        except _fastyaml.Fallback as e:
            logger.debug(
                "Loading %d characters of YAML with PyYAML instead of the native "
                "loader: %s",
                len(content),
                e,
            )
    return [doc for doc in yaml.load_all(content, Loader=YAML_LOADER) if doc]


def dump_yaml(doc: Any, stream: Any) -> None:
    """Write a single YAML document to ``stream``."""
    stream.write(dump_all_yaml([doc], readable=True))


def dump_all_yaml(docs: list[Any], *, readable: bool = False) -> str:
    """Serialize documents into a single multi-document YAML string.

    The native dumper writes the same bytes as PyYAML's CDumper with the
    representer above, which the manifest-id annotation depends on. It hands
    whatever it does not cover, such as types other than the JSON-like ones
    and objects that appear twice in a document, back to PyYAML.

    ``readable`` also permits literal blocks containing trailing spaces,
    without changing their content. File output uses this mode; manifest-id
    hashing keeps the original serialization so presentation changes do not
    change the identity of an object.
    """
    if _fastyaml is None:
        _warn_native_yaml_unavailable()
    else:
        try:
            return _fastyaml.dump_all(docs, readable=readable)
        except _fastyaml.Fallback as e:
            logger.debug(
                "Dumping %s with PyYAML instead of the native dumper: %s",
                _describe_documents(docs),
                e,
            )
    stream = io.StringIO()
    yaml.dump_all(
        docs,
        stream,
        Dumper=_ReadableDumper if readable else YAML_DUMPER,
        default_flow_style=False,
        sort_keys=False,
        allow_unicode=True,
    )
    return stream.getvalue()


def _strip_helm_from_metadata(metadata: dict) -> None:
    for key in ("labels", "annotations"):
        if key in metadata and metadata[key] is not None:
            metadata[key] = {
                k: v
                for k, v in metadata[key].items()
                if not k.startswith("helm.sh/")
                and not (k == "app.kubernetes.io/managed-by" and v == "Helm")
            }
            if not metadata[key]:
                del metadata[key]


def strip_helm_metadata(doc: dict) -> dict:
    """Remove helm-specific labels and annotations from a Kubernetes manifest."""
    _strip_helm_from_metadata(doc.get("metadata") or {})
    template_metadata = (doc.get("spec") or {}).get("template", {}).get("metadata")
    if template_metadata:
        _strip_helm_from_metadata(template_metadata)
    return doc


def _annotate_large_crd(doc: dict) -> None:
    """Avoid overflowing the 256 KiB annotation limit with client-side apply."""
    if (
        doc.get("kind") != "CustomResourceDefinition"
        or doc.get("apiVersion", "").partition("/")[0] != "apiextensions.k8s.io"
    ):
        return

    metadata = doc.get("metadata") or {}
    annotations = metadata.get("annotations") or {}
    # kubectl replaces, rather than embeds, any previous last-applied value.
    saved_annotations = {
        key: value
        for key, value in annotations.items()
        if key != LAST_APPLIED_ANNOTATION
    }
    saved_metadata = {**metadata, "annotations": saved_annotations}
    configuration = json.dumps(
        {**doc, "metadata": saved_metadata}, separators=(",", ":")
    )
    # Go's JSON encoder escapes HTML characters. ASCII escaping also gives a
    # conservative estimate for Unicode, whose UTF-8 representation is shorter.
    for char in "<>&":
        configuration = configuration.replace(char, f"\\u{ord(char):04x}")
    annotation_size = (
        len(configuration.encode("utf-8"))
        + 1  # trailing newline in kubectl's serialized configuration
        + len(LAST_APPLIED_ANNOTATION)
        + sum(
            len(key.encode("utf-8")) + len(value.encode("utf-8"))
            for key, value in saved_annotations.items()
        )
    )
    if annotation_size < CRD_CLIENT_SIDE_APPLY_BUDGET:
        return

    options = [
        option.strip()
        for option in annotations.get(ARGO_SYNC_OPTIONS_ANNOTATION, "").split(",")
        if option.strip()
        and option.strip().partition("=")[0].strip() != "ServerSideApply"
    ]
    options.append("ServerSideApply=true")
    annotations[ARGO_SYNC_OPTIONS_ANNOTATION] = ",".join(options)
    doc.setdefault("metadata", {})["annotations"] = annotations


def write_documents(
    documents: list[dict],
    output_dir: Path,
    namespace: str | None,
    app_name: str | None = None,
    crd_scopes: dict[tuple[str, str], str] | None = None,
) -> set[Path]:
    """Write each Kubernetes document to its own file under ``output_dir``.

    Args:
        documents: Kubernetes objects to write
        output_dir: Base output directory
        namespace: Namespace for objects that do not set one themselves
        app_name: If provided, written as a comment at the top of each file
        crd_scopes: Scopes of custom resources, as returned by
            :func:`~manifest_builder.k8s.load_crd_scopes`. Read from
            ``documents`` when not given.

    Returns:
        Set of paths written

    Raises:
        ValueError: If an object maps to a file already written during this run,
            which would otherwise leave only the last one. The file name is built
            from the kind and name alone, so objects of the same kind and name
            in different API groups collide.
    """
    if crd_scopes is None:
        crd_scopes = load_crd_scopes(documents)
    written: set[Path] = set()
    for doc in documents:
        kind = doc.get("kind", "unknown")
        name = doc.get("metadata", {}).get("name", "unknown")
        try:
            strip_helm_metadata(doc)
        except Exception as e:
            raise RuntimeError(
                f"Failed to strip helm metadata from {kind}/{name}: {e}"
            ) from e

        if not kind or not name:
            continue

        _annotate_large_crd(doc)

        if is_cluster_scoped(doc, crd_scopes):
            subdir = "cluster"
        else:
            subdir = doc.get("metadata", {}).get("namespace") or namespace
            if subdir is None:
                raise ValueError(
                    f"Cannot write namespaced resource {kind}/{name} without a namespace"
                )
        dest_dir = output_dir / subdir
        dest_dir.mkdir(parents=True, exist_ok=True)

        filename = _manifest_filename(kind, name)
        output_path = dest_dir / filename

        stamp_manifest_id(doc)
        with _written_paths_lock:
            if output_path in _written_paths:
                raise ValueError(
                    f"{subdir}/{filename} would be written twice; the second is "
                    f"{doc.get('apiVersion')} {kind}/{name}. Rename one of them: the "
                    "file name is built from the kind and name alone."
                )
            _written_paths.add(output_path)

        with open(output_path, "w") as f:
            if app_name:
                f.write(f"# Source: {app_name}\n")
            dump_yaml(doc, f)

        logger.debug(f"Wrote {subdir}/{filename}")
        written.add(output_path)

    return written


def stamp_manifest_id(doc: dict) -> None:
    """Annotate ``doc`` with a hash of its content, as it is about to be written."""
    manifest_id = hashlib.sha256(dump_all_yaml([doc]).encode()).hexdigest()[:16]
    metadata = doc.setdefault("metadata", {})
    # Assigning to a key a chart left null keeps it where the chart put it.
    if metadata.get("annotations") is None:
        metadata["annotations"] = {}
    metadata["annotations"][MANIFEST_ID_ANNOTATION] = manifest_id


def _manifest_filename(kind: str, name: str) -> str:
    """Return a filesystem-safe manifest filename for a Kubernetes object."""
    return f"{kind.lower()}-{name}.yaml".replace(":", "_")


def _expand_lists(
    documents: list[dict], default_namespace: str | None = None
) -> list[tuple[dict, str | None]]:
    """Replace ``kind: List`` documents with the objects they carry.

    Some charts wrap several objects in a single ``List``. Each item becomes a
    document of its own, and nested lists are expanded too.

    Returns:
        Each document paired with the namespace of the list it came from, which
        is the namespace to fall back on for that document
    """
    expanded: list[tuple[dict, str | None]] = []
    for doc in documents:
        if doc.get("kind") != "List":
            expanded.append((doc, default_namespace))
            continue

        items = doc.get("items") or []
        if not isinstance(items, list):
            name = doc.get("metadata", {}).get("name")
            raise TypeError(f"items of List {name} is not a list")

        list_namespace = (doc.get("metadata") or {}).get("namespace")
        if not isinstance(list_namespace, str):
            list_namespace = default_namespace
        for item in items:
            if not isinstance(item, dict):
                name = doc.get("metadata", {}).get("name")
                raise TypeError(f"item of List {name} is not a mapping")
            expanded.extend(_expand_lists([item], list_namespace))

    return expanded


def write_manifests(
    content: str,
    output_dir: Path,
    namespace: str,
    app_name: str | None = None,
) -> set[Path]:
    """
    Split YAML content into individual documents and write each to a separate file.

    Files are named following the pattern: kind-name.yaml, written into
    output_dir/<namespace>/ for namespaced resources or output_dir/cluster/
    for cluster-scoped resources, where a CustomResourceDefinition among the
    documents decides the scope of the kinds it defines. ``kind: List``
    documents are expanded so each item they carry gets its own file, falling
    back to the list's namespace rather than the chart namespace.

    Args:
        content: YAML manifest content with multiple documents
        output_dir: Base output directory
        namespace: Kubernetes namespace (used for namespaced resources)
        app_name: If provided, written as a comment at the top of each file

    Returns:
        Set of paths written

    Raises:
        OSError: If files cannot be written
    """
    expanded = _expand_lists(load_all_yaml(content))

    # Filter out Helm test hook documents and log them
    filtered_documents: list[tuple[dict, str | None]] = []
    skipped_hooks = 0
    for doc, list_namespace in expanded:
        kind = doc.get("kind", "unknown")
        annotations = doc.get("metadata", {}).get("annotations") or {}
        if not isinstance(annotations, dict):
            raise TypeError(
                f"failed to read annotations on object {kind} from {app_name}, "
                f"item annotations is not a dict"
            )
        hook_value = annotations.get("helm.sh/hook")
        if hook_value is not None:
            name = doc.get("metadata", {}).get("name")
            skipped_hooks += 1
            logger.debug(f"Skipping {kind} {name} (helm.sh/hook={hook_value})")
        else:
            filtered_documents.append((doc, list_namespace))
    if skipped_hooks:
        logger.info(f"Skipped {skipped_hooks} helm hook objects")

    documents = [doc for doc, _ in filtered_documents]
    crd_scopes = load_crd_scopes(documents)

    # Add namespace to namespaced resources that don't already have one
    for doc, list_namespace in filtered_documents:
        if (
            doc.get("kind")
            and not is_cluster_scoped(doc, crd_scopes)
            and "namespace" not in doc.get("metadata", {})
        ):
            doc.setdefault("metadata", {})["namespace"] = list_namespace or namespace

    return write_documents(documents, output_dir, namespace, app_name, crd_scopes)
