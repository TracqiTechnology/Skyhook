; What a class body assigns or annotates, and what its methods assign to `self`.
(class_definition body: (block (expression_statement (assignment left: (identifier) @name) @definition.field)))
((assignment left: (attribute object: (identifier) @_self attribute: (identifier) @name)) @definition.field (#eq? @_self "self"))
