from __future__ import annotations

import inspect
from collections.abc import Callable
from dataclasses import dataclass, field
from inspect import signature
from typing import TYPE_CHECKING, Any

from sillo.validation import (
    CompiledValidator,
    ParameterExtractor,
    SolvedParamDependency,
    compile_validator,
    raise_if_errors,
)

if TYPE_CHECKING:
    from sillo.core.http import HttpContext

# =============================================================================
# User-facing API
# =============================================================================


class Depend:
    """
    Declares a dependency-injection marker for a handler or dependency parameter.

    Used as a parameter default to signal that the value should be produced by
    calling ``dependency`` rather than extracted from the request.

    By default a dependency callable takes no context: its first parameter is
    analyzed like any other, eligible for ``Depend`` or an extractor default,
    and nothing is passed positionally at call time. Pass
    ``get_context=True`` for a dependency that needs the active context — an
    ``HttpContext`` on an HTTP route, a ``WebSocketContext`` on a WebSocket
    route — and it is then invoked exactly like a route handler, with the
    context as its first positional parameter. Further parameters, either
    way, may themselves be ``Depend`` or extractor markers, forming a graph
    that is resolved at request time.

    Attributes:
        dependency: The callable whose return value will be injected. ``None``
            is permitted only for a bare router-level ``Depend()`` placeholder,
            which the solver skips.
        get_context: Whether ``dependency`` receives the context positionally.
        use_cache: Whether the resolved value is cached for the rest of the
            request. Defaults to ``True``.
    """

    def __init__(
        self,
        dependency: Callable[..., Any] | None = None,
        *,
        get_context: bool = False,
        use_cache: bool = True,
    ) -> None:
        """
        Initialize a Depend marker around a dependency callable.

        Args:
            dependency: The callable that produces the value to inject. May be
                a regular function, an async function, a generator, or an async
                generator. Pass ``None`` only for a bare router-level
                placeholder.
            get_context: Whether ``dependency`` takes the active context as its
                first positional parameter. Defaults to ``False`` — most
                dependencies (a settings object, a computed value, a
                sub-dependency built from other extractors) need no context at
                all, and their first parameter is treated like any other,
                eligible for ``Depend`` or an extractor default. Pass
                ``True`` for a dependency that does need it — a database
                connection pulled off ``ctx.app.state``, the current user read
                from ``ctx`` — and it is then invoked like a route handler,
                context as its first positional parameter.
            use_cache: Whether the resolved value is cached for the rest of
                the request. Defaults to ``True``: declaring the same
                dependency twice in one request calls it once and reuses the
                result. Pass ``False`` for a dependency that must run every
                time it is declared.

        Returns:
            None. This constructor initializes the ``Depend`` marker instance.

        Example::

            async def get_db(ctx):
                return await Database.connect()

            @app.get("/items")
            async def list_items(ctx, db=Depend(get_db, get_context=True)):
                return json(await db.query("SELECT * FROM items"))

            # A dependency that only needs the context reads it off its first
            # parameter, with get_context=True — there is no marker on the
            # dependency function itself to read it from:
            def current_user(ctx):
                return ctx.state.user

            # The default: a dependency that needs no context at all.
            def settings() -> Settings:
                return Settings()

            @app.get("/config")
            async def show(ctx, cfg=Depend(settings)):
                return json(cfg.dict())
        """
        self.dependency = dependency
        self.get_context = get_context
        self.use_cache = use_cache

    def __class_getitem__(cls, item: Any):
        """
        Support generic subscript syntax for type-checker compatibility.

        Allows ``Depend`` to be used with subscript notation (e.g.,
        ``Depend[SomeType]``) without raising a ``TypeError``. This is
        primarily for static type-checker support and does not alter
        runtime behavior.

        Args:
            item: The type or types used in the subscript expression.
                This value is ignored at runtime.

        Returns:
            The ``Depend`` class itself, unchanged, regardless of the
            subscript argument provided.
        """
        return cls


@dataclass(slots=True)
class ExecutionStep:
    """
    Represents a single step in the flattened dependency execution plan.

    Each execution step wraps a ``Dependant`` node and marks whether it is
    the root (final) dependency whose kwargs should be returned to the
    caller. The execution plan is a pre-computed, depth-first ordered list
    of these steps, enabling iterative (non-recursive) resolution of the
    entire dependency graph at request time.

    Attributes:
        dependant: The ``Dependant`` node to execute at this step, containing
            the callable, its sub-dependencies, and parameter extractors.
        is_root: A boolean flag indicating whether this step represents the
            root dependency. When ``True``, the solver returns the collected
            kwargs instead of executing the callable. Defaults to ``False``.
    """

    dependant: Dependant
    is_root: bool = False


@dataclass(slots=True)
class Dependant:
    """
    Represents a single node in the dependency injection resolution graph.

    A ``Dependant`` wraps a callable and holds all the metadata needed to
    execute it during dependency resolution: its sub-dependencies, parameter
    extractors, introspection flags (coroutine, generator, async generator),
    and a pre-computed flat execution plan for iterative solving.

    The dependency tree is built statically by ``get_dependant`` during route
    registration, and the execution plan is flattened via depth-first traversal
    so that runtime resolution is a simple iterative loop with zero recursion.

    Attributes:
        call: The wrapped callable that produces the dependency value. May be
            a regular function, async function, generator, or async generator.
            Can be ``None`` for the root dependant that represents the handler
            itself.
        name: The parameter name under which this dependency's result is stored
            in the resolved values dictionary. ``None`` for the root node.
        dependencies: A list of child ``Dependant`` nodes representing direct
            sub-dependencies declared via ``Depend()`` defaults.
        param_extractors: A list of solved parameter extractor dependencies
            (e.g., ``Query``, ``Header``, ``Cookie``) that pull values from
            specific parts of the incoming request.
        is_coroutine: ``True`` if ``call`` is an ``async def`` function.
        is_generator: ``True`` if ``call`` is a synchronous generator function.
        is_async_generator: ``True`` if ``call`` is an async generator function.
        cache_key: The tuple used as a cache key for deduplication. Every
            dependant gets one — ``(callable, tuple_of_nested_Depend_names)`` —
            so repeated resolutions of the same callable within a single
            request reuse the first result. Nested dependencies declared under
            the same names share an entry.
        use_cache: Whether this dependency's result is cached and reused
            within the request. Defaults to ``True``; ``Depend(fn,
            use_cache=False)`` opts a dependency out.
        validator: The ``CompiledValidator`` holding the Pydantic models built
            for this callable's validated parameters, or ``None`` when it
            declares none. Compiled once here at registration so request-time
            validation performs no signature introspection.
        _execution_plan: A pre-computed flat list of ``ExecutionStep`` objects
            representing the depth-first traversal order for iterative solving.
        _validator_plan: A pre-computed tuple of ``(node id, validator)`` pairs
            for every node in the execution plan that declares validated
            parameters. Empty for the common case, which lets request handling
            skip validation with a single truth test instead of walking the
            tree. Built once, at registration.
        _needs_form: Whether any node in the tree declares form or file
            parameters, so the form body is parsed once per request rather than
            being checked for per node.
        needs_context: Whether ``call`` takes the active context as its first
            positional parameter. Mirrors the owning ``Depend(get_context=...)``
            marker; ``True`` for the root dependant, which is always the route
            handler itself.
    """

    call: Callable[..., Any] | None = None
    name: str | None = None
    dependencies: list[Dependant] = field(default_factory=list)
    param_extractors: list[SolvedParamDependency] = field(default_factory=list)
    validator: CompiledValidator | None = None
    is_coroutine: bool = False
    is_generator: bool = False
    is_async_generator: bool = False
    cache_key: tuple[Callable[..., Any], tuple[str, ...]] | None = None
    use_cache: bool = True
    needs_context: bool = True
    _execution_plan: list[ExecutionStep] = field(default_factory=list)
    _validator_plan: tuple[tuple[int, CompiledValidator], ...] = ()
    _needs_form: bool = False


# =============================================================================
# Analysis phase — build the Dependant tree from a callable's signature
# =============================================================================


def get_dependant(
    call: Callable[..., Any],
    name: str | None = None,
    *,
    strict_validation: bool = False,
    needs_context: bool = True,
    use_cache: bool = True,
) -> Dependant:
    """
    Analyze a callable's signature and build a Dependant dependency tree.

    Inspects the parameters of the given callable to discover dependency
    injection markers (``Depend`` instances) and parameter extractors
    (``ParameterExtractor`` instances such as ``Query``, ``Header``,
    ``Cookie``). Recursively builds a tree of ``Dependant`` nodes for
    nested dependencies, then flattens the tree into an execution plan
    for efficient iterative resolution at request time.

    Args:
        call: The callable to analyze. Can be a regular function, async
            function, generator, or async generator. Its signature is
            inspected to discover ``Depend`` and ``ParameterExtractor``
            default values on each parameter.
        name: An optional name to assign to this dependant node. Typically
            corresponds to the parameter name in the parent callable's
            signature. Used as the key when storing resolved values.
        strict_validation: When ``True``, markers written in the pre-Pydantic
            style are compiled onto the validated path as well, so missing or
            malformed values produce a 422 instead of the historical 500.
            Propagates to nested dependencies so a whole application validates
            consistently.
        needs_context: Whether ``call`` takes the active context as its first
            positional parameter. ``True`` by default. Set to ``False`` for a
            dependency built from ``Depend(fn, get_context=False)``, whose
            first parameter is analyzed like any other rather than reserved
            for the context.
        use_cache: Whether the resolved value is reused when this callable is
            resolved again in the same request. ``True`` by default; mirrors
            ``Depend(fn, use_cache=False)`` for an opted-out dependency.

    Returns:
        A fully constructed ``Dependant`` instance with its dependency tree,
        parameter extractors, introspection flags, cache key, and pre-computed
        execution plan populated and ready for resolution.

    Example::

        async def get_db(ctx):
            return await Database.connect()

        dependant = get_dependant(get_db, name="db")
        # dependant.call == get_db
        # dependant.is_coroutine == True
    """
    sig = signature(call)
    deps: list[Dependant] = []
    markers: list[tuple[str, ParameterExtractor]] = []
    cache_key_parts: list[str] = []

    # When this callable takes a context, its first positional parameter is
    # that context slot — passed positionally at call time, exactly as a route
    # handler receives `ctx`, so it is never a sub-dependency or an extractor.
    # A `Depend(fn, get_context=False)` callable takes no such slot, so every
    # one of its parameters is analyzed like any other.
    params = list(sig.parameters.items())
    if needs_context:
        params = params[1:]

    for param_name, param in params:
        default = param.default

        if isinstance(default, Depend):
            sub = get_dependant(
                default.dependency,
                param_name,
                strict_validation=strict_validation,
                needs_context=default.get_context,
                use_cache=default.use_cache,
            )
            deps.append(sub)
            cache_key_parts.append(param_name)

        elif isinstance(default, ParameterExtractor):
            markers.append((param_name, default))

    # Compiling here partitions the markers: those written in the pre-Pydantic
    # style stay on the synchronous extractor path they have always used, while
    # the rest are folded into per-location Pydantic models. Both halves are
    # produced by a single pass so the two paths cannot disagree about aliases.
    validator = compile_validator(
        markers,
        name=getattr(call, "__name__", "handler"),
        strict=strict_validation,
    )
    extractors = list(validator.legacy)

    # Every dependant gets a cache key, so a callable resolved twice in the
    # same request runs once regardless of whether it has sub-dependencies.
    # Dependencies that must run on every declaration opt out with
    # `Depend(fn, use_cache=False)`; the solver honours that flag and simply
    # ignores the key.
    cache_key: tuple[Callable[..., Any], tuple[str, ...]] = (
        call,
        tuple(cache_key_parts),
    )

    dependant = Dependant(
        call=call,
        name=name,
        dependencies=deps,
        param_extractors=extractors,
        validator=validator if validator.is_active else None,
        is_coroutine=inspect.iscoroutinefunction(call),
        is_generator=inspect.isgeneratorfunction(call),
        is_async_generator=inspect.isasyncgenfunction(call),
        cache_key=cache_key,
        use_cache=use_cache,
        needs_context=needs_context,
    )
    dependant._execution_plan = _build_execution_plan(dependant)

    # Flatten the validators out of the execution plan once, so a request only
    # has to test a tuple for emptiness rather than walk the tree looking for
    # work that usually is not there.
    validator_plan = tuple(
        (id(step.dependant), step.dependant.validator)
        for step in dependant._execution_plan
        if step.dependant.validator is not None
    )
    dependant._validator_plan = validator_plan
    dependant._needs_form = any(v.needs_form for _, v in validator_plan)

    return dependant


def _build_execution_plan(root: Dependant) -> list[ExecutionStep]:
    """
    Build a flattened execution plan from a dependency tree via DFS traversal.

    Performs a recursive depth-first traversal of the ``Dependant`` tree rooted
    at ``root``, emitting an ``ExecutionStep`` for each non-root node in
    post-order (children before parents). A final step wrapping the root node
    with ``is_root=True`` is appended at the end. This produces a flat list
    that the solver can iterate through without recursion.

    Args:
        root: The root ``Dependant`` node of the dependency tree. Its
            sub-dependencies are traversed recursively to build the
            complete execution plan.

    Returns:
        A list of ``ExecutionStep`` instances in depth-first post-order,
        with the root step marked as ``is_root=True`` at the end of the
        list. All child steps appear before the root step.
    """
    steps: list[ExecutionStep] = []

    def _collect(node: Dependant) -> None:
        for sub in node.dependencies:
            _collect(sub)
            steps.append(ExecutionStep(dependant=sub))

    _collect(root)
    steps.append(ExecutionStep(dependant=root, is_root=True))
    return steps


def _collect_kwargs(
    node: Dependant,
    values: dict[str, Any],
    ctx: HttpContext | None,
    validated: dict[int, dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """
    Collect keyword arguments for executing a dependency node.

    Gathers the keyword arguments needed to call a ``Dependant`` node's
    callable by combining resolved sub-dependency values, parameter extractor
    results, and validated parameters. The context is not among them — it is
    passed positionally as the callable's first argument by
    ``_execute_dependency``.

    Args:
        node: The ``Dependant`` node whose arguments are being collected.
            Its ``dependencies`` and ``param_extractors`` fields determine
            which values are gathered.
        values: A dictionary of already-resolved dependency results, keyed
            by dependency name. Sub-dependency values are looked up here.
        ctx: The active context object (``HttpContext`` or ``WebSocketContext``),
            or ``None`` if not available. Passed to parameter extractors.
        validated: Values produced by the Pydantic validators, keyed by the
            id of the ``Dependant`` they belong to. Resolved ahead of this
            call because body and form parsing are asynchronous, whereas this
            function is deliberately synchronous.

    Returns:
        A dictionary of keyword arguments to unpack into the node's callable
        after its positional context argument.
    """
    kwargs: dict[str, Any] = {
        dep.name: values[dep.name] for dep in node.dependencies if dep.name
    }
    for ext in node.param_extractors:
        kwargs[ext.param_name] = ext.extractor.extract(ctx)
    if validated:
        node_values = validated.get(id(node))
        if node_values:
            kwargs.update(node_values)
    return kwargs


async def resolve_validated_params(
    dependant: Dependant,
    ctx: HttpContext | None,
) -> dict[int, dict[str, Any]]:
    """
    Run every Pydantic validator in a dependency tree against the request.

    Walks the pre-computed execution plan and validates each node that
    declared validated parameters. Failures from every node and every request
    location are accumulated and reported together, so a client with a bad
    query parameter *and* a malformed body learns about both in one response
    rather than one per round trip.

    Form payloads are read through the request's own caching accessor, so
    declaring form fields across several dependencies parses the payload only
    once. JSON bodies are not handled here — they are declared with the
    ``request_model=`` route argument and validated by the route.

    Args:
        dependant: The root ``Dependant`` whose execution plan should be
            walked. Nodes without a validator are skipped.
        ctx: The active context (``HttpContext`` or ``WebSocketContext``). When
            ``None`` there is nothing to validate against and an empty mapping
            is returned.

    Returns:
        A mapping from ``id(dependant_node)`` to the validated keyword
        arguments for that node. Empty when no node declares validated
        parameters.

    Raises:
        RequestValidationError: If any declared parameter failed validation.
    """
    resolved: dict[int, dict[str, Any]] = {}
    errors: list[dict[str, Any]] = []

    if ctx is None:
        # Every validator reads from the request, so there is nothing to
        # check without one. Saying so once beats guarding at each use.
        return resolved

    # Parsed once for the whole tree rather than per node; the request caches
    # the result anyway, but this also keeps the await off the per-node path.
    form = await ctx.form if dependant._needs_form else None

    for node_id, validator in dependant._validator_plan:
        node_values, node_errors = validator.validate_sync(ctx)
        if node_errors:
            errors.extend(node_errors)

        if validator.form_spec is not None:
            form_values, form_errors = validator.validate_form(form)
            node_values.update(form_values)
            if form_errors:
                errors.extend(form_errors)

        resolved[node_id] = node_values

    if errors:
        raise_if_errors(errors)
    return resolved


DependencyCache = dict[tuple[Callable[..., Any], tuple[str, ...]], Any]

#: Shared empty mapping returned when a tree declares no validated parameters.
#: Only ever read, never mutated, so one instance is safe to share.
_NO_VALIDATED: dict[int, dict[str, Any]] = {}


async def solve_dependencies(
    dependant: Dependant,
    ctx: HttpContext | None = None,
    dependency_cache: DependencyCache | None = None,
    cleanup_callbacks: list[Callable[[], Any]] | None = None,
) -> dict[str, Any]:
    """
    Resolve all dependencies in a Dependant tree iteratively using the execution plan.

    Walks through the pre-computed execution plan of the given ``Dependant``,
    executing each dependency node in order and collecting results. Supports
    caching to avoid redundant executions and handles async generators and
    sync generators by registering cleanup callbacks for teardown.

    Args:
        dependant: The root ``Dependant`` node whose execution plan should
            be resolved. The plan was built during route registration by
            ``get_dependant``.
        ctx: The active context object (``HttpContext`` or
            ``WebSocketContext``). Passed to parameter extractors and as the
            first positional argument of every dependency callable. May be
            ``None`` for non-request contexts.
        dependency_cache: An optional dictionary for caching resolved
            dependency values across the resolution. If ``None``, a fresh
            empty cache is created. Keys are ``(callable, param_names)``
            tuples; values are the resolved results.
        cleanup_callbacks: An optional list to which generator teardown
            callbacks are appended. After the request is handled, the
            framework calls each callback to close generators properly.

    Returns:
        A dictionary mapping parameter names to their resolved values for
        the root dependant. These are the keyword arguments that should be
        passed to the route handler.

    Raises:
        RuntimeError: If a dependant node has no callable to execute
            (propagated from ``_execute_dependency``).
    """
    cache: DependencyCache = dependency_cache if dependency_cache is not None else {}
    cleanups: list[Callable[[], Any]] = (
        cleanup_callbacks if cleanup_callbacks is not None else []
    )
    values: dict[str, Any] = {}
    # The overwhelmingly common case is a route with nothing to validate. Test
    # the precomputed plan first so those requests never allocate a coroutine.
    validated = (
        await resolve_validated_params(dependant, ctx)
        if dependant._validator_plan and ctx is not None
        else _NO_VALIDATED
    )

    for step in dependant._execution_plan:
        sub = step.dependant

        if sub.use_cache and sub.cache_key and sub.cache_key in cache:
            if sub.name:
                values[sub.name] = cache[sub.cache_key]
            continue

        kwargs = _collect_kwargs(sub, values, ctx, validated)

        if step.is_root:
            return kwargs

        result = await _execute_dependency(sub, ctx, kwargs, cleanups)

        if sub.use_cache and sub.cache_key:
            cache[sub.cache_key] = result

        if sub.name:
            values[sub.name] = result

    return {}


async def _execute_dependency(
    dependant: Dependant,
    ctx: HttpContext | None,
    kwargs: dict[str, Any],
    cleanup_callbacks: list[Callable[[], Any]],
) -> Any:
    """
    Execute a single dependency node and return its produced value.

    The callable is invoked like a route handler: ``ctx`` is passed as the
    first positional argument, then ``kwargs``. Dispatches on the dependant's
    introspection flags across four callable types: async generators (yield
    one value then register an ``aclose`` cleanup), sync generators (yield one
    value then register a ``close`` cleanup), async functions (awaited), and
    regular functions (called directly).

    Args:
        dependant: The ``Dependant`` node to execute. Must have a non-``None``
            ``call`` attribute. The execution strategy is determined by the
            ``is_async_generator``, ``is_generator``, and ``is_coroutine``
            flags on this node.
        ctx: The active context (``HttpContext`` or ``WebSocketContext``),
            passed as the callable's first positional argument. May be ``None``
            when a dependency is solved outside a request.
        kwargs: The keyword arguments to pass after ``ctx``. Collected by
            ``_collect_kwargs`` from resolved sub-dependencies and parameter
            extractors.
        cleanup_callbacks: A mutable list to which generator teardown
            callbacks are appended. For generator-based dependencies, a
            lambda capturing the generator object is added so that the
            framework can properly close it after the request completes.

    Returns:
        The value produced by the dependency callable. For generators, this
        is the first yielded value. For async generators, this is the first
        value from ``__anext__``. For coroutines, the awaited result. For
        regular functions, the direct return value.

    Raises:
        RuntimeError: If the dependant node has no callable assigned
            (``dependant.call`` is ``None``).
    """
    func = dependant.call
    if func is None:
        raise RuntimeError("Dependant node has no callable to execute")
    func = _resolve_override(func, ctx)
    args: tuple[Any, ...] = (ctx,) if dependant.needs_context else ()

    if dependant.is_async_generator:
        agen = func(*args, **kwargs)
        value = await agen.__anext__()
        cleanup_callbacks.append(lambda agen=agen: agen.aclose())
        return value

    if dependant.is_generator:
        gen = func(*args, **kwargs)
        value = next(gen)
        cleanup_callbacks.append(lambda gen=gen: gen.close())
        return value

    if dependant.is_coroutine:
        return await func(*args, **kwargs)

    return func(*args, **kwargs)


def _resolve_override(
    func: Callable[..., Any], ctx: HttpContext | None
) -> Callable[..., Any]:
    """Swap in a test double registered on ``app.dependency_overrides``.

    ``func`` is looked up by identity against the *original* dependency
    callable — the one written in the ``Depend(...)`` default, which is also
    what the caching key and the ``is_coroutine`` / ``is_generator`` /
    ``is_async_generator`` flags on the ``Dependant`` were derived from at
    registration time. An override therefore has to share that shape: a
    generator dependency needs a generator override, and so on — this call
    site does not re-inspect the replacement.

    Overrides live on the application (``scope["base_app"]``), reached
    through the context, so one dict covers every route and every nested
    dependency in one request regardless of which router matched it. Outside
    a request — ``ctx`` is ``None``, or the app was never asked to build one
    — there is nothing to look the override up on, and ``func`` runs as
    written.
    """
    if ctx is None:
        return func
    app = getattr(ctx, "scope", {}).get("base_app")
    overrides = getattr(app, "dependency_overrides", None)
    if not overrides:
        return func
    return overrides.get(func, func)
