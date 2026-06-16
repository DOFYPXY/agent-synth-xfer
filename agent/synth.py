"""Synthesis workflow helpers."""

import asyncio
import json
from pathlib import Path
import time

from pydantic_ai import Agent, FunctionToolset
from pydantic_ai.exceptions import (
    ModelHTTPError,
    UnexpectedModelBehavior,
    UsageLimitExceeded,
)
from pydantic_ai.usage import UsageLimits

from agent.agent_solution_set import AgentSolutionSet
from agent.stitch.overlap import overlap_by_sibling
from synth_xfer._util.domain import AbstractDomain

from .prompts import DomainFragment, fill_template, load_domain_fragment
from .util import (
    CollectiveLibrary,
    EvalArgs,
    ExampleContainer,
    LibraryState,
    SynthesisResult,
    SynthesisTask,
    eval_transformer,
    get_op_output_dir,
    save_file,
    summarize_token_usage,
    verify_transformer,
)


def _is_invalid_prompt_error(e: ModelHTTPError) -> bool:
    """True if a 400 was the provider's `invalid_prompt` moderation flag.

    OpenAI's Responses API rejects the whole (cumulative) prompt with
    `code: invalid_prompt` when its input moderation trips, which on long
    agentic runs is usually a false positive on replayed reasoning/output.
    """
    if e.status_code != 400:
        return False
    body = e.body
    if isinstance(body, dict):
        error = body.get("error")
        code = body.get("code") or (
            error.get("code") if isinstance(error, dict) else None
        )
        if code == "invalid_prompt":
            return True
    return "invalid_prompt" in str(body)


def _make_initial_prompt(task: SynthesisTask, domain: AbstractDomain) -> str:
    return (
        f"Synthesize the {domain.name} transfer function for operation "
        f"{task.op_name} (file: {task.op_file})."
    )


def build_agent_instructions(
    template: str,
    op_name: str,
    op_file: str,
    domain: AbstractDomain,
    fragment: DomainFragment,
) -> str:
    """Instantiate agent_instructions.md template with task and domain values."""
    return fill_template(template, domain, fragment, op_name=op_name, op_file=op_file)


class SynthesisAgent:
    """One persistent agent per synthesis task, reused across library-learning rounds."""

    def __init__(
        self,
        task: SynthesisTask,
        args,
        api_key: str,
        current_lib: LibraryState,
        current_examples: ExampleContainer,
        eval_args: EvalArgs,
    ) -> None:
        self._task = task
        self._args = args
        self._library = current_lib
        self._soln_iters: list[str] = []
        self._current_round: int = 0
        self._eval_call_idx: int = 0
        self._eval_args = eval_args
        self._examples = current_examples
        self._sibling_transformers = CollectiveLibrary(results={})
        self._domain = eval_args.domain
        self._domain_fragment = load_domain_fragment(args.domains_dir, self._domain)
        self.base_toolset = FunctionToolset()
        self.collective_toolset = FunctionToolset()
        self.ll_toolset = FunctionToolset()
        self.meet_toolset = FunctionToolset()
        self._agent = self._build_agent(args, api_key)
        self.solution_set = AgentSolutionSet(
            current_lib, self._sibling_transformers, self._domain
        )

    def update_library(self, new_lib: LibraryState) -> None:
        """Update the library used by this agent's tools."""
        self._library = new_lib
        self.solution_set.library = new_lib

    def update_examples(self, new_examples: ExampleContainer) -> None:
        """Update the examples used by this agent's tools."""
        self._examples = new_examples

    def update_siblings(self, new_siblings: CollectiveLibrary) -> None:
        """Update the collective library used by this agent's tools."""
        print(
            f"[DEBUG] [{self._task.op_name.upper()}] CollectiveLibrary contains: "
            f"{', '.join(new_siblings.op_names())}",
            flush=True,
        )
        self._sibling_transformers = new_siblings
        self.solution_set.collective_library = new_siblings

    def _build_agent(self, args, api_key: str) -> Agent:
        del api_key  # Reserved for future model/provider auth parity.
        task = self._task
        domain = self._domain
        template_path: Path = args.template
        spec_path: Path = args.spec
        instructions_path: Path = (
            args.meet_instructions if args.meet else args.agent_instructions
        )

        @self.base_toolset.tool_plain
        def get_task_bundle() -> str:
            """Return JSON with op_name, op_file, and op_content.

            op_content is the MLIR module from op_file and includes:
            - concrete_op: the concrete operator whose transfer function you must
              synthesize.
            - op_constraint (optional): a predicate over concrete inputs; concretizations
              that violate it are out of scope.
            """
            print(f"[{task.op_name.upper()}] [TOOL] get_task_bundle", flush=True)
            op_path = Path(task.op_file)
            if not op_path.is_file():
                return f"Error: op file {str(op_path)!r} does not exist."
            bundle = {
                "op_name": task.op_name,
                "op_file": str(op_path),
                "op_content": op_path.read_text(encoding="utf-8"),
            }
            return json.dumps(bundle)

        @self.base_toolset.tool_plain
        def get_program_templates() -> str:
            """Return the MLIR output templates (agent/template.mlir)."""
            print(f"[{task.op_name.upper()}] [TOOL] get_program_templates", flush=True)
            if not template_path.is_file():
                return f"Error: template file {str(template_path)!r} does not exist."
            return template_path.read_text(encoding="utf-8")

        @self.base_toolset.tool_plain
        def get_dialect_spec() -> str:
            """Return the transfer dialect specification (types, allowed operators, and
            semantics). Use only operators listed here; do not introduce unsupported
            constructs (for example, loops)."""
            print(f"[{task.op_name.upper()}] [TOOL] get_dialect_spec", flush=True)
            if not spec_path.is_file():
                return f"Error: spec file {str(spec_path)!r} does not exist."
            return spec_path.read_text(encoding="utf-8")

        @self.base_toolset.tool_plain
        def list_mlir_examples() -> str:
            """List names of MLIR example programs demonstrating transfer dialect syntax
            and patterns. Use get_mlir_example(name) or search_mlir_examples(query) to
            study them before writing your candidate."""
            print(f"[{task.op_name.upper()}] [TOOL] list_mlir_examples", flush=True)
            return json.dumps(self._examples.names())

        @self.base_toolset.tool_plain
        def get_mlir_example(name: str) -> str:
            """Return the MLIR source of an example program by name. Use the name
            returned by list_mlir_examples()."""
            print(
                f"[{task.op_name.upper()}] [TOOL] get_mlir_example: {name!r}", flush=True
            )
            if not name.endswith(".mlir"):
                name += ".mlir"
            for ex in self._examples:
                if name == ex.name:
                    return ex.text
            return (
                f"Error: example {name!r} does not exist. Call list_mlir_examples() to "
                "see available examples."
            )

        @self.base_toolset.tool_plain
        def search_mlir_examples(query: str) -> str:
            """Search inside examples by substring 'query' to understand the usage of
            operators. Returns JSON array of matches with name and snippet."""
            print(
                f"[{task.op_name.upper()}] [TOOL] search_mlir_examples: {query!r}",
                flush=True,
            )
            top_k = 3
            if top_k <= 0:
                return "[]"
            q = query.strip()
            if not q:
                return "[]"
            matches: list[dict] = []
            for ex in self._examples:
                idx = ex.text.find(q.lower())
                if idx == -1:
                    continue
                start = max(0, idx - 200)
                end = min(len(ex.text), idx + 200)
                matches.append(
                    {
                        "name": ex.name,
                        "start": start,
                        "end": end,
                        "snippet": ex.text[start:end],
                    }
                )
                if len(matches) >= top_k:
                    break
            return json.dumps(matches)

        @self.base_toolset.tool_plain
        def run_eval_tool(transformer_mlir: str) -> str:
            """Evaluate the generated transformer MLIR for the current operation (named
            @<DomainName>_<op>). Pass the raw MLIR code as a string. Uses `--exact-bw`
            bitwidths from the CLI (default 8).

            First line is always a short summary:
            - Sound %: fraction of inputs where the abstract output is sound
            - Exact %: fraction where the result matches the optimal transfer (full
              precision)
            - Dist: sound-distance metric for this eval

            If the transformer is not fully sound or not fully exact, following lines may
            include a short legend and up to a few concrete counterexamples per bitwidth
            (unsound vs imprecise), labeled with bw=..., so you can see inputs, your
            abstract output, and the optimal abstract output.
            """
            print(f"[{task.op_name.upper()}] [TOOL] run_eval_tool", flush=True)
            full_library = [func.source for func in self._library.functions] + [
                result.solution_text
                for _, result in self._sibling_transformers
                if result.solution_text
            ]
            summary, eval_result = eval_transformer(
                [transformer_mlir],
                self._eval_args,
                lib=full_library,
            )
            print(
                f"[{task.op_name.upper()}] [TOOL] run_eval_tool result:\n{summary}",
                flush=True,
            )
            if eval_result and eval_result.is_sound():
                self._soln_iters.append(transformer_mlir)
            return summary

        @self.base_toolset.tool_plain
        def run_verify_tool(transformer_mlir: str) -> str:
            """SMT-verify the candidate transformer at bitwidths 4, 8, 16, 32, 64.

            Returns one line per bitwidth, plus an overall verdict on the first line:
            - VERIFIED sound at all checked bitwidths
            - UNSOUND or TIMEOUT at one or more bitwidths
            - error: ... (parse / setup failure)

            Each per-bw line is one of:
            - bw=<n>: VERIFIED sound
            - bw=<n>: UNSOUND, counterexample: ...
            - bw=<n>: TIMEOUT

            Use this AFTER `run_eval_tool` reports 100% sound to confirm soundness
            symbolically.
            """
            print(f"[{task.op_name.upper()}] [TOOL] run_verify_tool", flush=True)
            full_library = [func.source for func in self._library.functions] + [
                result.solution_text
                for _, result in self._sibling_transformers
                if result.solution_text
            ]
            summary, _ = verify_transformer(
                transformer_mlir,
                self._eval_args,
                lib=full_library,
            )
            print(
                f"[{task.op_name.upper()}] [TOOL] run_verify_tool result:\n{summary}",
                flush=True,
            )
            return summary

        @self.collective_toolset.tool_plain
        def list_sibling_transformers() -> str:
            """List transfer functions synthesized for other operators in this domain
            (from the previous round). Use these as reference implementations to
            understand domain-specific patterns and idioms that may apply to your
            operator. Each sibling is also callable: it is in scope as a helper during
            run_eval_tool, so you may invoke it with `func.call` instead of inlining its
            logic (call it by the @-symbol in its func.func signature).

            Returns a JSON array of {name, exact_pct}. All siblings are sound; exact_pct
            (0-100, higher is better) reports how precise each one is, so prefer studying
            and calling high-precision siblings.
            """
            print(
                f"[{task.op_name.upper()}] [TOOL] list_sibling_transformers", flush=True
            )
            entries = []
            for op_name in self._sibling_transformers.op_names():
                entry = {}
                er = self._sibling_transformers[op_name].eval_result
                if er is None:
                    entry["exact_pct"] = None
                else:
                    entry["exact_pct"] = round(er.get_exact_prop() * 100, 2)
                entry["name"] = op_name
                entries.append(entry)

            return json.dumps(entries)

        @self.collective_toolset.tool_plain
        def get_sibling_transformer(name: str) -> str:
            """Return the MLIR source of a sibling transfer function by operator name.
            Sibling transformers are synthesized by other agents for different operators
            in this domain — study them for reusable abstractions and common
            implementation strategies. The returned source is also callable: invoke it
            from your transformer with `func.call @<symbol>(...)`, using the
            `@<DomainName>_<op>` symbol shown in its func.func signature, rather than
            copying its body. Do not redefine the sibling's func.func in your output.

            The source is prefixed with a comment reporting the sibling's precision
            (Exact %); all siblings are sound. A high-precision sibling is a safer thing
            to call or adapt than a low-precision one."""
            print(
                f"[{task.op_name.upper()}] [TOOL] get_sibling_transformer: {name!r}",
                flush=True,
            )

            for op_name in self._sibling_transformers.op_names():
                if name == op_name:
                    result = self._sibling_transformers[op_name]
                    solution_text = result.solution_text
                    if not solution_text:
                        return f"No valid transformer exists for {name}"
                    q = {}
                    if result.eval_result:
                        q["exact_pct"] = round(
                            result.eval_result.get_exact_prop() * 100, 2
                        )
                    else:
                        q["exact_pct"] = None
                    if q["exact_pct"] is None:
                        header = f"// sibling {op_name}: sound (precision unknown)\n"
                    else:
                        header = f"// sibling {op_name}: sound, Exact {q['exact_pct']}%\n"
                    return header + solution_text
            return (
                f"Error: example {name!r} does not exist. Call "
                "list_sibling_transformers() to see available siblings."
            )

        @self.collective_toolset.tool_plain
        def search_sibling_transformers(query: str) -> str:
            """Search sibling transfer functions by substring query to find related
            implementations. Useful for locating operators that use a specific construct
            or pattern (e.g., search for an operator name or MLIR op to find examples of
            its use). Returns JSON array of matches with name, snippet, and the sibling's
            precision (exact_pct). Matching siblings are callable: rather than copy a
            match, you can `func.call` the sibling it came from (by the @-symbol in its
            func.func signature), and you can prefer higher-precision matches."""
            print(
                f"[{task.op_name.upper()}] [TOOL] search_sibling_transformers: {query!r}",
                flush=True,
            )
            top_k = 3
            if top_k <= 0:
                return "[]"
            q = query.strip()
            if not q:
                return "[]"
            matches: list[dict] = []
            for op_name in self._sibling_transformers.op_names():
                result = self._sibling_transformers[op_name]
                text = result.solution_text
                if not text:
                    continue
                idx = text.find(q.lower())
                if idx == -1:
                    continue
                start = max(0, idx - 200)
                end = min(len(text), idx + 200)
                if result.eval_result:
                    exact_pct = round(result.eval_result.get_exact_prop() * 100, 2)
                else:
                    exact_pct = None
                matches.append(
                    {
                        "name": f"{op_name}",
                        "start": start,
                        "end": end,
                        "snippet": text[start:end],
                        "exact_pct": exact_pct,
                    }
                )
                if len(matches) >= top_k:
                    break

            return json.dumps(matches)

        @self.collective_toolset.tool_plain
        def compute_reusability(transformer_mlir: str) -> str:
            """Score how structurally similar your transformer is to the sibling
            transformers in this domain — a proxy for how reusable/modular it is.

            Output:
            - An overall score 0-100% (higher = more structurally similar to the family;
              roughly
            - A per-sibling breakdown (most to least similar) so you can see which
              sibling to study or call via get_sibling_transformer(name).

            This is an ADVISORY signal. Never trade away soundness or precision
            to raise it — prefer a structure that is both precise and shared, but
            precision wins on conflict.
            """
            print(
                f"[{task.op_name.upper()}] [TOOL] compute_reusability",
                flush=True,
            )
            siblings = [
                (op_name, self._sibling_transformers[op_name].solution_text)
                for op_name in self._sibling_transformers.op_names
                if self._sibling_transformers[op_name].solution_text
            ]
            if not siblings:
                return (
                    "No sibling transformers are available to compare against yet, so a "
                    "reusability score cannot be computed (expected in early rounds)."
                )
            try:
                scores = overlap_by_sibling(
                    candidate_mlir=transformer_mlir,
                    family_mlir=[text for _, text in siblings if text],
                    depth=3,
                )
            except Exception as e:
                return f"error computing reusability: {e}"
            if not scores:
                return (
                    "Could not parse your transformer MLIR, so reusability could not be "
                    "computed. Make sure it passes run_eval_tool first, then retry."
                )

            overall = round(sum(scores) / len(scores) * 100)
            ranked = sorted(
                zip((name for name, _ in siblings), scores),
                key=lambda ns: ns[1],
                reverse=True,
            )
            breakdown = ", ".join(f"{name} {round(s * 100)}%" for name, s in ranked)
            return (
                f"Reusability score: {overall}% (0-100%, higher = more structural "
                f"overlap with the {len(siblings)} sibling transformer(s); shared "
                "structure is what can be factored into library functions).\n"
                f"Per-sibling similarity (most to least): {breakdown}.\n"
                "To raise it, reuse the structure of the most-similar siblings "
                "(study them with get_sibling_transformer, or `func.call` them "
                "directly). Advisory only: do not sacrifice Sound %/Exact % for it."
            )

        @self.ll_toolset.tool_plain
        def list_library_functions() -> str:
            """List shared MLIR helper functions available for use in your transfer
            function. Returns a JSON dict of function names to docstrings. Call
            get_library_function(name) to retrieve the full source of any entry."""
            print(f"[{task.op_name.upper()}] [TOOL] list_library_functions", flush=True)
            funcs = {
                func.function_name: func.docstring for func in self._library.functions
            }
            return json.dumps(funcs)

        @self.ll_toolset.tool_plain
        def get_library_function(name: str) -> str:
            """Return the MLIR source of a shared helper function by name. Use
            list_library_functions() to see available names. Call these helpers with
            func.call if they simplify your implementation."""
            print(
                f"[{task.op_name.upper()}] [TOOL] get_library_function: {name!r}",
                flush=True,
            )
            for func in self._library.functions:
                if func.function_name == name:
                    return func.source

            return (
                f"Error: function {name!r} does not exist in the library. Call "
                "list_library_functions() to see available functions."
            )

        @self.meet_toolset.tool_plain
        def get_existing_solutions() -> str:
            """Return the MLIR source of all solutions currently in the solution set.
            Each solution will be combined with your candidate via meet when eval_improve
            is called. Use this to understand what cases are already covered before
            writing a new candidate."""
            print(f"[{task.op_name.upper()}] [TOOL] get_existing_solutions", flush=True)
            if not self.solution_set.solutions:
                return "No solutions in the solution set yet."
            return "\n\n".join(self.solution_set.solutions)

        @self.meet_toolset.tool_plain
        def run_eval_improve(transformer_mlir: str) -> str:
            """Evaluate the transformer MLIR combined with all previously accepted
            solutions via meet. Returns two summary lines so you can compare before and
            after:

            Previous: Sound/Exact/Dist of the existing solution set alone
            Updated:  Sound/Exact/Dist after adding your candidate via meet

            Each line has the format: Sound %: ..., Exact %: ..., Dist: ...
            - Sound %: fraction of inputs where the abstract output is sound
            - Exact %: fraction where the result matches the optimal transfer (full
              precision)
            - Dist: sound-distance metric for this eval
            An improvement shows higher Exact % or lower Dist on the Updated line.

            If the combined transformer is not fully sound or not fully precise,
            following lines may include a short legend and up to a few concrete
            counterexamples per bitwidth (unsound vs imprecise labeled with bw=..., so
            you can see inputs, your abstract output, and the optimal abstract output.
            """

            print(f"[{task.op_name.upper()}] [TOOL] run_eval_improve:", flush=True)
            summary, eval_result = self.solution_set.eval_improve(
                transformer_mlir,
                self._eval_args,
            )
            print(
                f"[{task.op_name.upper()}] [TOOL] run_eval_improve result:\n{summary}",
                flush=True,
            )

            round_tag = f"r{self._current_round}"
            call_tag = f"{self._eval_call_idx}"
            self._eval_call_idx += 1
            op_output_dir = get_op_output_dir(Path(self._args.output), task.op_name)
            _ = save_file(
                transformer_mlir,
                op_output_dir,
                f"{round_tag}_{task.op_name}_{call_tag}_xfer.mlir",
            )
            _ = save_file(
                summary, op_output_dir, f"{round_tag}_{task.op_name}_{call_tag}_eval.txt"
            )
            if eval_result and eval_result.is_sound():
                self._soln_iters.append(transformer_mlir)

            return summary

        return Agent(
            name="TransformerSynthesizer",
            instructions=build_agent_instructions(
                instructions_path.read_text(encoding="utf-8").strip(),
                task.op_name,
                task.op_file,
                domain,
                self._domain_fragment,
            ),
            model=args.synth_model,
        )

    async def run(self, round_num: int, num_rounds: int) -> tuple[object, list[str]]:
        """Run one synthesis round. Returns (final_output, run_result, inp,
        evalled_transformers)."""
        self._soln_iters = []
        self._current_round = round_num
        self._eval_call_idx = 0
        toolsets = [self.base_toolset]
        if self._args.meet:
            toolsets += [self.meet_toolset]
        if round_num <= 0:
            user_content = f"{_make_initial_prompt(self._task, self._domain)}\n"
        elif self._args.collective_learn:
            toolsets += [self.collective_toolset]
            if round_num == 1:
                user_content = (
                    "The sibling transformers from round 0 are now available. Use "
                    "list_sibling_transformers(), get_sibling_transformer(name), and "
                    "search_sibling_transformers(query) to study how other operators in "
                    "this domain are implemented, identify common patterns, and adapt "
                    "any useful strategies to your operator. Siblings are callable: you "
                    "can `func.call` a sibling (by the @-symbol in its func.func "
                    "signature) directly from your transformer instead of inlining its "
                    "logic. Call compute_reusability(mlir) to see how structurally "
                    "similar your candidate is to the siblings: prefer building from the "
                    "same idioms so shared logic can be factored into the library, but "
                    "never trade away soundness or precision (Sound %/Exact %) to raise "
                    "it. Then revise your current solution."
                )
            elif round_num == num_rounds and not self._args.no_ll:
                toolsets += [self.ll_toolset]
                user_content = (
                    "You have been provided the list_library_functions() and "
                    "get_library_function(name) tools. Use them to search and retrieve "
                    "helper functions, and revise your solution to use them where "
                    "applicable."
                )
            else:
                user_content = (
                    f"The sibling transformers have been updated for round {round_num}. "
                    "Call list_sibling_transformers()/get_sibling_transformer(name)/"
                    "search_sibling_transformers(query) to search and retrieve relevant "
                    "sibling transformers, and revise your solution to adapt patterns to "
                    "improve precision. Siblings are callable: prefer `func.call`ing a "
                    "sibling (by the @-symbol in its func.func signature) over inlining "
                    "its logic. Use compute_reusability(mlir) to check how much structure "
                    "you share with the siblings and which sibling is most similar; "
                    "increase shared structure where it does not cost soundness or "
                    "precision."
                )
        elif not self._args.no_ll:
            toolsets += [self.ll_toolset]
            if round_num == 1:
                user_content = (
                    "You have been provided the list_library_functions() and "
                    "get_library_function(name) tools. Use them to search and retrieve "
                    "helper functions, and revise your solution to use them where "
                    "applicable."
                )
            else:
                user_content = (
                    f"The library has been updated for round {round_num}. Call "
                    "list_library_functions() and get_library_function() to search and "
                    "retrieve the new helper functions, then revise your solution to "
                    "reuse them where applicable."
                )
        else:
            user_content = f"{_make_initial_prompt(self._task, self._domain)}\n"

        soft_limit = self._args.max_turns - 2
        user_content += (
            f"\nYou have at most {soft_limit} iterations to complete this task. If you "
            "are about to exceed this limit, stop and return the MLIR solution you have "
            "generated so far."
        )
        try:
            available_tools = []
            for t in toolsets:
                available_tools += list(t.tools.keys())
            print(
                f"[DEBUG] [{self._task.op_name.upper()}] Tools available to agent: "
                f"{', '.join(available_tools)}"
            )

            result = await self._agent.run(
                user_content,
                usage_limits=UsageLimits(request_limit=self._args.max_turns),
                toolsets=toolsets,
            )
        except ModelHTTPError as e:
            if not _is_invalid_prompt_error(e):
                raise
            print(
                f"[{self._task.op_name.upper()}] Prompt flagged by provider "
                f"moderation (invalid_prompt); skipping this op and returning "
                f"{len(self._soln_iters)} solution(s) collected so far."
            )
            result = None
        except UsageLimitExceeded as e:
            print(
                f"[{self._task.op_name.upper()}] Request limit hit ({e}); "
                f"returning {len(self._soln_iters)} solution(s) collected so far."
            )
            result = None
        except UnexpectedModelBehavior as e:
            print(
                f"[{self._task.op_name.upper()}] Unexpected model behavior ({e}); "
                f"returning {len(self._soln_iters)} solution(s) collected so far."
            )
            result = None
        return result, list(self._soln_iters)


async def run_single_synthesis_task(
    synth_agent: SynthesisAgent,
    round_num: int,
    num_rounds: int,
    args,
) -> SynthesisResult:
    """Run one synthesis task with the persistent agent."""
    tag = f"[{synth_agent._task.op_name.upper()}]"
    print(f"{tag} Synthesizing: round={round_num}, op={synth_agent._task.op_name}")

    output_dir = Path(args.output)
    op_output_dir = get_op_output_dir(output_dir, synth_agent._task.op_name)

    run_result = None
    synthesis_time = 0.0
    if args.mock_synth:
        mock_path = Path(args.examples_dir) / synth_agent._domain.name / "top.mlir"
        soln_iters = [mock_path.read_text()]
    else:
        print(f"{tag} Using model: {args.synth_model}")
        t0 = time.monotonic()
        run_result, soln_iters = await synth_agent.run(round_num, num_rounds)
        synthesis_time = time.monotonic() - t0

    if not args.mock_synth and run_result is not None:
        print(f"{tag} {summarize_token_usage(run_result)}")

    if soln_iters == []:
        print(f"{tag} No valid transformer generated by the agent.")
        return SynthesisResult(synth_agent._task, [], False, "")

    transformer_file = save_file(
        soln_iters[-1],
        op_output_dir,
        f"r{round_num}_{synth_agent._task.op_name}_xfer.mlir",
    )
    print(f"{tag} Transformer: {transformer_file}")

    print(f"{tag} Evaluating transformer...")
    eval_t0 = time.monotonic()
    if args.meet:
        eval_summary, eval_result = synth_agent.solution_set.eval_improve(
            soln_iters[-1],
            synth_agent._eval_args,
            no_previous=True,
        )
    else:
        full_library = [func.source for func in synth_agent._library.functions] + [
            result.solution_text
            for _, result in synth_agent._sibling_transformers
            if result.solution_text
        ]
        eval_summary, eval_result = eval_transformer(
            [soln_iters[-1]],
            synth_agent._eval_args,
            lib=full_library,
        )
    eval_time = time.monotonic() - eval_t0
    print(f"{tag} Eval result: {eval_summary}")
    save_file(
        f"synthesis_time: {synthesis_time:.2f}s\n"
        f"eval_time: {eval_time:.2f}s\n\n{eval_summary}",
        op_output_dir,
        f"r{round_num}_{synth_agent._task.op_name}_eval.txt",
    )

    verify_summary, problems = verify_transformer(
        soln_iters[-1],
        synth_agent._eval_args,
        lib=[func.source for func in synth_agent._library.functions],
    )
    print(f"{tag} Verify result: {verify_summary}")
    is_sound = problems is not None and not problems

    return SynthesisResult(
        task=synth_agent._task,
        solution_iters=soln_iters,
        is_sound=is_sound,
        eval_summary=eval_summary,
        eval_result=eval_result,
    )


async def run_synthesis_tasks(
    synth_agents: dict[str, SynthesisAgent],
    tasks: list[SynthesisTask],
    round_num: int,
    num_rounds: int,
    args,
) -> list[SynthesisResult]:
    """Run synthesis tasks either in parallel or sequentially based on args.parallel."""
    if args.parallel:
        return list(
            await asyncio.gather(
                *[
                    run_single_synthesis_task(
                        synth_agents[t.op_name], round_num, num_rounds, args
                    )
                    for t in tasks
                ]
            )
        )
    results = []
    for task in tasks:
        results.append(
            await run_single_synthesis_task(
                synth_agents[task.op_name], round_num, num_rounds, args
            )
        )
    return results
