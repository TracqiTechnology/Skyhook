; Every name a declaration brings into scope (@var), with its declared type (@type) or,
; for `var y = new Vehicle()`, the type it is built from (@ctor).
(formal_parameter type: (_) @type name: (identifier) @var)
(local_variable_declaration type: (_) @type declarator: (variable_declarator name: (identifier) @var))
(local_variable_declaration declarator: (variable_declarator name: (identifier) @var value: (object_creation_expression type: (type_identifier) @ctor)))
(field_declaration type: (_) @type declarator: (variable_declarator name: (identifier) @var))
(catch_formal_parameter (catch_type (type_identifier) @type) name: (identifier) @var)
; Names that hide one further out.
(lambda_expression parameters: (identifier) @var)
(inferred_parameters (identifier) @var)
(enhanced_for_statement type: (_) @type name: (identifier) @var)
(instanceof_expression right: (_) @type name: (identifier) @var)
