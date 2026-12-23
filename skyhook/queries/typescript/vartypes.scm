; Every name a declaration brings into scope (@var), with its type when it gives one (@type),
; or the class it is built from (@ctor). A class's fields are read through `this.`.
(variable_declarator name: (identifier) @var)
(variable_declarator name: (identifier) @var type: (type_annotation) @type)
(variable_declarator name: (identifier) @var value: (new_expression constructor: (identifier) @ctor))
(required_parameter pattern: (identifier) @var)
(required_parameter pattern: (identifier) @var type: (type_annotation) @type)
(optional_parameter pattern: (identifier) @var)
(optional_parameter pattern: (identifier) @var type: (type_annotation) @type)
(public_field_definition name: (property_identifier) @var type: (type_annotation) @type)
(public_field_definition name: (property_identifier) @var value: (new_expression constructor: (identifier) @ctor))
; Names that hide one further out.
(arrow_function parameter: (identifier) @var)
(for_in_statement left: (identifier) @var)
(catch_clause parameter: (identifier) @var)
