; Properties: a constructor's `val`/`var` parameters and those a class body declares.
(class_parameter ["val" "var"] . (identifier) @name) @definition.field
(class_body (property_declaration (variable_declaration (identifier) @name)) @definition.field)
