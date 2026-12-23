((call target: (identifier) @_kw (arguments (call target: (identifier) @name))) (#any-of? @_kw "def" "defp" "defmacro" "defmacrop" "defguard" "defguardp" "defdelegate")) @definition.function
((call target: (identifier) @_kw (arguments (binary_operator left: (call target: (identifier) @name)))) (#any-of? @_kw "def" "defp" "defmacro" "defmacrop" "defguard" "defguardp")) @definition.function
((call target: (identifier) @_kw (arguments . (identifier) @name)) (#any-of? @_kw "def" "defp" "defmacro" "defmacrop")) @definition.function
((call target: (identifier) @_kw (arguments (alias) @name)) (#any-of? @_kw "defmodule" "defprotocol")) @definition.module
; A behaviour's callback, `@callback create(config :: map()) :: :ok`: a function with no body of its own.
((unary_operator operand: (call target: (identifier) @_kw (arguments (binary_operator left: (call target: (identifier) @name))))) (#any-of? @_kw "callback" "macrocallback")) @definition.function
((unary_operator operand: (call target: (identifier) @_kw (arguments (binary_operator left: (binary_operator left: (call target: (identifier) @name)))))) (#any-of? @_kw "callback" "macrocallback")) @definition.function
