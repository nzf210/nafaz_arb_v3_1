# GLOSSARY.md Format

Use a concise glossary of project-specific domain language.

```md
# {Context Name}

{One or two sentences describing the context and why it exists.}

## Language

**{Canonical term}**:
{One or two sentences defining what the term is and how it relates to other terms.}
_Avoid_: {Synonyms or overloaded alternatives}
```

## Rules

- Choose one canonical term when several names refer to the same concept; list alternatives under `_Avoid_`.
- Keep definitions to one or two sentences and define what a concept is, not implementation behavior.
- Bold other glossary terms referenced in a definition.
- Include only concepts specific to this project's domain, not general programming vocabulary.
- Group terms by meaningful domain area when useful; otherwise keep one concise list.
- For multiple bounded contexts, create a root `GLOSSARY-MAP.md` that points to each context glossary and describes their relationships. Ask when the correct context is unclear.
