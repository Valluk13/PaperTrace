# Валидация судьи людьми (human_final, КП3)

Независимая ручная проверка вердиктов LLM-судьи и ансамбля на выборке утверждений из режимов C (PaperTrace) и B (Vanilla RAG).

## Методика

- Источник: `judge_sample_human.csv` (всего строк: 70).
- Размечено людьми (`human_final` или согласие `human_rater1 == human_rater2`): **70** (пар для Cohen's kappa с учётом всех расхождений: 0, неразрешённых расхождений без `human_final`: 0).
- Критерий: `good` — на странице есть фрагмент, из которого утверждение прямо следует; `trash` — утверждение не подтверждается указанной страницей.

## Результаты

| Показатель | Значение |
|---|---|
| Cohen's kappa human_rater1 vs human_rater2 | н/д |
| Accuracy Judge 1 (strict) vs human_final | 45/70 = 0.64 (95% CI 0.53–0.74), FP 5, FN 20 |
| Accuracy Judge 1 (semantic) vs human_final | 65/70 = 0.93 (95% CI 0.84–0.97), FP 5, FN 0 |
| Accuracy Judge 2 vs human_final | 56/70 = 0.80 (95% CI 0.69–0.88), FP 2, FN 12 |
| Accuracy ансамбля (J1 + J2 + Arbiter) vs human_final | 56/70 = 0.80 (95% CI 0.69–0.88), FP 2, FN 12, арбитр вызван в 14/70 |

### Разбивка валидации людьми по режимам (C vs B)

| Режим | Строк | Accuracy Judge 1 vs human_final | FP | FN |
|---|---:|---|---:|---:|
| `mode_b_vanilla_rag` | 20 | 10/20 = 0.50 | 1 | 9 |
| `mode_c_papertrace` | 50 | 35/50 = 0.70 | 4 | 11 |

### Ошибки типа FP (Judge 1 сказал «да», человек «нет»)

| Утверждение | arXiv | стр. |
|---|---|---|
| However, existing RAG systems primarily focus on evaluating the generation aspect without specifically addressing their retrieval accuracy. | 2401.15391 | 8 |
| Input-guided Aggressive Decoding, as discussed in a technical report by Ge et al. in May 2022, is a special case of Speculative Decoding. | 2203.16487 | 8 |
| Distillspec, a method for improving Speculative Decoding via knowledge distillation, was introduced by a team including Ge, Rostamizadeh, K… | 2203.16487 | 12 |
| To defend against indirect prompt injection, various methods have been proposed, including instruction detection and tool result parsing. | 2601.04795 | 10 |
| The agentic AI framework demonstrated superior autonomy and efficiency, achieving a 100% Problem Formulation Rate and a 72% Solution Solved… | 2601.19607 | 8 |

### Ошибки типа FN (Judge 1 сказал «нет», человек «да»)

| Утверждение | arXiv | стр. |
|---|---|---|
| The method involves identifying hallucination-sensitive modules in the VideoLLM and applying activation engineering to mitigate hallucinati… | 2505.12826 | 2 |
| Several studies have extended activation engineering to address hallucinations in MLLMs for image-related tasks. | 2505.12826 | 17 |
| Retrieval-augmented generation (RAG) augments large language models (LLMs) by retrieving relevant knowledge, showing promising potential in… | 2401.15391 | 1 |
| Retrieval-Augmented Generation (RAG) enables Large Language Models (LLMs) to generate grounded responses by integrating external knowledge. | 2502.00306 | 1 |
| Yuan et al. have discussed the generation of comprehensive reviews using machine learning techniques, natural language generation, multi-do… | 2411.18583 | 2 |
| REALM, introduced by Guu et al., is a retrieval-augmented language model pre-training method. | 2402.12317 | 9 |
| Attackers can hijack the decision-making process of LLM agents by embedding adversarial instructions into the results of tool calls. | 2601.04795 | 1 |
| Multi-agent systems achieve complex tasks that are difficult for a single agent to complete through division of labor and collaboration amo… | 2411.18241 | 1 |
| Agentic AI is defined as an AI system with persistent objectives that can perceive its environment, plan over multiple steps, and act via t… | 2605.23989 | 3 |
| The first baseline for the DocCVQA task combines methods from word spotting and NLP Question Answering to retrieve relevant documents and a… | 2104.14336 | 8 |
| In Korean Question Answering systems, it is important to decrease the number of documents related to a question by retrieving documents tha… | 1512.05437 | 1 |
| PSRD significantly reduces the hallucination of LLaVA-1.5-7B by 50.0%, as measured by the CHAIR metric on AMBER and outperforms existing po… | 2604.17982 | 4 |
| Retrieval-augmented generation (RAG) systems enhance large language models (LLMs) by retrieving relevant knowledge, which helps mitigate LL… | 2401.15391 | 1 |
| Multi-agent systems are increasingly used to achieve complex tasks that are difficult for a single agent to complete, through division of l… | 2411.18241 | 1 |
| A reflection-driven self-optimization framework integrates agentic AI with high-fidelity network simulation in a closed-loop architecture, … | 2512.20640 | 1 |
| LLMs such as OpenAI GPT, Google PaLM, and Meta LLaMA are being utilized via API to generate security patches automatically, which is a cost… | 2308.13062 | 2 |
| Manual red teaming, which involves human experts crafting adversarial prompts to elicit unsafe responses from LLMs, is effective but unscal… | 2407.03876 | 1 |
| MHier-RAG, a novel multi-modal RAG model, leverages both textual and visual information across long-range pages to facilitate accurate ques… | 2508.00579 | 1 |
| A genetic algorithm (GA), a population-based meta-heuristic optimization method, was first introduced by Holland and has been widely used f… | 2012.12248 | 2 |
| The provenance framework for agentic workflows, which tracks agent actions and decisions, is the first of its kind designed to support root… | 2508.02866 | 6 |

