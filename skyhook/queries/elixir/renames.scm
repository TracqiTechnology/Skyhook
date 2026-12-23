;; Modules that a file calls by another name (@as).
((call target: (identifier) @_kw (arguments (alias) @name (keywords (pair key: (keyword) @_as value: (alias) @as)))) (#any-of? @_kw "alias" "require") (#match? @_as "^as:"))
