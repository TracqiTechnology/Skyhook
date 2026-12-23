; Every name a declaration brings into scope (@var), and the class it is built from (@ctor).
(variable_declarator name: (identifier) @var)
(variable_declarator name: (identifier) @var value: (new_expression constructor: (identifier) @ctor))
(formal_parameters (identifier) @var)
(field_definition property: (property_identifier) @var value: (new_expression constructor: (identifier) @ctor))
; Names that hide one further out.
(arrow_function parameter: (identifier) @var)
(for_in_statement left: (identifier) @var)
(catch_clause parameter: (identifier) @var)
