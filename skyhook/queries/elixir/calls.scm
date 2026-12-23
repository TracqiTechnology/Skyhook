((call target: (identifier) @name) @reference.call (#not-match? @name "^(def|defp|defmacro|defmacrop|defmodule|defprotocol|defimpl|defstruct|defdelegate|defguard|defguardp|defexception|defoverridable|alias|import|use|require|case|cond|if|unless|with|for|fn|do|test|describe|quote|unquote|receive|try|when)$"))
(call target: (dot left: (alias) @qualifier right: (identifier) @name)) @reference.call
(unary_operator operator: "@" operand: (call target: (identifier) @skip))
(unary_operator operator: "&" operand: (binary_operator left: (identifier) @name operator: "/")) @reference.call
((call target: (dot left: (identifier) @qualifier right: (identifier) @name)) @reference.call (#eq? @qualifier "__MODULE__"))
