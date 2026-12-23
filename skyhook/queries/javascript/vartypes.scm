; Every name a declaration brings into scope (@var), and the class it is built from (@ctor).
(variable_declarator name: (identifier) @var)
(variable_declarator name: (identifier) @var value: (new_expression constructor: (identifier) @ctor))
(formal_parameters (identifier) @var)
(field_definition property: (property_identifier) @var value: (new_expression constructor: (identifier) @ctor))
; Names that hide one further out.
(arrow_function parameter: (identifier) @var)
(for_in_statement left: (identifier) @var)
(catch_clause parameter: (identifier) @var)
; Destructured names hide one further out too: `({ car }) =>`, `for (const [car] of xs)`.
(object_pattern (shorthand_property_identifier_pattern) @var)
(pair_pattern value: (identifier) @var)
(array_pattern (identifier) @var)
(assignment_pattern left: (identifier) @var)
(object_assignment_pattern left: (shorthand_property_identifier_pattern) @var)
(rest_pattern (identifier) @var)
; A member assigned where it is made: `this.spare = new Vehicle()` (@member, read through `this.`).
(assignment_expression left: (member_expression object: (this) property: (property_identifier) @member) right: (new_expression constructor: (identifier) @ctor))
