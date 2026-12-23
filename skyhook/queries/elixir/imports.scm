((call target: (identifier) @_kw (arguments (alias) @name)) (#any-of? @_kw "alias" "import" "use" "require"))
((call target: (identifier) @_kw (arguments (dot left: (alias) @prefix right: (tuple (alias) @name)))) (#any-of? @_kw "alias" "import" "use" "require"))
((call target: (identifier) @_kw (arguments (alias) @name (keywords (pair key: (keyword) @_as value: (alias) @as)))) (#any-of? @_kw "alias" "require") (#match? @_as "^as:"))
