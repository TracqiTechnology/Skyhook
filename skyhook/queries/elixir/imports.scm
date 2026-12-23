((call target: (identifier) @_kw (arguments (alias) @name)) (#any-of? @_kw "alias" "import" "use" "require"))
((call target: (identifier) @_kw (arguments (dot left: (alias) @prefix right: (tuple (alias) @name)))) (#any-of? @_kw "alias" "import" "use" "require"))
((unary_operator operator: "@" operand: (call target: (identifier) @_kw (arguments (alias) @name))) (#eq? @_kw "before_compile"))
