((call target: (identifier) @_kw (arguments (call target: (identifier) @name))) (#any-of? @_kw "def" "defp" "defmacro" "defmacrop" "defguard" "defguardp" "defdelegate")) @definition.function
((call target: (identifier) @_kw (arguments (binary_operator left: (call target: (identifier) @name)))) (#any-of? @_kw "def" "defp" "defmacro" "defmacrop" "defguard" "defguardp")) @definition.function
((call target: (identifier) @_kw (arguments . (identifier) @name)) (#any-of? @_kw "def" "defp" "defmacro" "defmacrop")) @definition.function
((call target: (identifier) @_kw (arguments (alias) @name)) (#any-of? @_kw "defmodule" "defprotocol")) @definition.module
