((call target: (identifier) @_kw (arguments (alias) @name)) (#any-of? @_kw "alias" "import" "use" "require"))
((call target: (identifier) @_kw (arguments (dot left: (alias) @prefix right: (tuple (alias) @name)))) (#any-of? @_kw "alias" "import" "use" "require"))
