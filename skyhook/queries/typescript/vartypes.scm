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
; Destructured names hide one further out too: `({ car }) =>`, `for (const [car] of xs)`.
(object_pattern (shorthand_property_identifier_pattern) @var)
(pair_pattern value: (identifier) @var)
(array_pattern (identifier) @var)
(assignment_pattern left: (identifier) @var)
(object_assignment_pattern left: (shorthand_property_identifier_pattern) @var)
(rest_pattern (identifier) @var)
; A member assigned where it is made: `this.spare = new Vehicle()` (@member, read through `this.`).
(assignment_expression left: (member_expression object: (this) property: (property_identifier) @member) right: (new_expression constructor: (identifier) @ctor))
; `constructor(private car: Vehicle)` declares the member car, and so do `readonly` and `override`.
(required_parameter (accessibility_modifier) pattern: (identifier) @member type: (type_annotation) @type)
(optional_parameter (accessibility_modifier) pattern: (identifier) @member type: (type_annotation) @type)
(required_parameter "readonly" pattern: (identifier) @member type: (type_annotation) @type)
(optional_parameter "readonly" pattern: (identifier) @member type: (type_annotation) @type)
(required_parameter (override_modifier) pattern: (identifier) @member type: (type_annotation) @type)
(optional_parameter (override_modifier) pattern: (identifier) @member type: (type_annotation) @type)
