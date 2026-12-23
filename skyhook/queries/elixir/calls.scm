((call target: (identifier) @name) @reference.call (#not-match? @name "^(def|defp|defmacro|defmacrop|defmodule|defprotocol|defimpl|defstruct|defdelegate|defguard|defguardp|defexception|defoverridable|alias|import|use|require|case|cond|if|unless|with|for|fn|do|test|describe|quote|unquote|receive|try|when)$"))
(call target: (dot left: (alias) @qualifier right: (identifier) @name)) @reference.call
(unary_operator operator: "@" operand: (call target: (identifier) @skip))
(unary_operator operator: "&" operand: (binary_operator left: (identifier) @name operator: "/")) @reference.call
((call target: (dot left: (identifier) @qualifier right: (identifier) @name)) @reference.call (#eq? @qualifier "__MODULE__"))
; `adapter.create(config)`, `state.adapter.create(config)`: a module held in a variable (skyhook.links
; binds a behaviour's own call to its callback; no module is named `adapter`, so the ladder binds none)
((call target: (dot left: (identifier) @qualifier right: (identifier) @name) (arguments)) @reference.call (#match? @qualifier "^[a-z]"))
(call target: (dot left: (call target: (dot)) @qualifier right: (identifier) @name) (arguments)) @reference.call
