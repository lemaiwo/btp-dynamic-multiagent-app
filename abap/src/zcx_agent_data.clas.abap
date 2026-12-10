CLASS zcx_agent_data DEFINITION
  PUBLIC
  INHERITING FROM cx_static_check
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    INTERFACES if_t100_message.

    CONSTANTS:
      BEGIN OF not_enabled,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '001',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF not_enabled,
      BEGIN OF no_read_authority,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '002',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF no_read_authority,
      BEGIN OF no_call_authority,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '003',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF no_call_authority,
      BEGIN OF field_not_exposed,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '004',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF field_not_exposed,
      BEGIN OF invalid_name,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '005',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF invalid_name,
      BEGIN OF query_failed,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '006',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF query_failed,
      BEGIN OF not_found,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '007',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF not_found,
      BEGIN OF function_failed,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '008',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE 'MV_V2',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF function_failed,
      BEGIN OF invalid_parameter,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '009',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF invalid_parameter,
      BEGIN OF not_mappable,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '010',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE 'MV_V2',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF not_mappable,
      BEGIN OF unknown_entity_set,
        msgid TYPE symsgid VALUE 'ZAGENT_DATA',
        msgno TYPE symsgno VALUE '011',
        attr1 TYPE scx_attrname VALUE 'MV_V1',
        attr2 TYPE scx_attrname VALUE '',
        attr3 TYPE scx_attrname VALUE '',
        attr4 TYPE scx_attrname VALUE '',
      END OF unknown_entity_set.

    DATA mv_v1 TYPE symsgv READ-ONLY.
    DATA mv_v2 TYPE symsgv READ-ONLY.

    METHODS constructor
      IMPORTING
        textid   LIKE if_t100_message=>t100key OPTIONAL
        previous LIKE previous OPTIONAL
        iv_v1    TYPE csequence OPTIONAL
        iv_v2    TYPE csequence OPTIONAL.

ENDCLASS.


CLASS zcx_agent_data IMPLEMENTATION.

  METHOD constructor ##ADT_SUPPRESS_GENERATION.
    super->constructor( previous = previous ).
    mv_v1 = iv_v1.
    mv_v2 = iv_v2.
    CLEAR me->textid.
    IF textid IS INITIAL.
      if_t100_message~t100key = query_failed.
    ELSE.
      if_t100_message~t100key = textid.
    ENDIF.
  ENDMETHOD.

ENDCLASS.
