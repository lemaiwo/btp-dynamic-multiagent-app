"! Describes the fields of a table, DDIC view or CDS entity as OData
"! properties: EDM type, length, key flag and label, restricted by the
"! ZAGENT_DATA_FLD rules of the object.
"! Describes the fields of a table, DDIC view or CDS entity as OData
"! properties: EDM type, length, key flag and label, restricted by the
"! ZAGENT_DATA_FLD rules of the object.
CLASS zcl_agent_data_fields DEFINITION
  PUBLIC
  FINAL
  CREATE PUBLIC.

  PUBLIC SECTION.
    TYPES:
      BEGIN OF ty_field,
        fieldname  TYPE fieldname,
        edm_type   TYPE string,
        max_length TYPE i,
        precision  TYPE i,
        scale      TYPE i,
        is_key     TYPE abap_bool,
        is_client  TYPE abap_bool,
        label      TYPE string,
        rollname   TYPE rollname,
      END OF ty_field.
    TYPES tt_fields TYPE STANDARD TABLE OF ty_field WITH DEFAULT KEY.

    CONSTANTS:
      BEGIN OF c_edm,
        string    TYPE string VALUE `String`,
        datetime  TYPE string VALUE `DateTime`,
        time      TYPE string VALUE `Time`,
        byte      TYPE string VALUE `Byte`,
        int16     TYPE string VALUE `Int16`,
        int32     TYPE string VALUE `Int32`,
        int64     TYPE string VALUE `Int64`,
        decimal   TYPE string VALUE `Decimal`,
        double    TYPE string VALUE `Double`,
        binary    TYPE string VALUE `Binary`,
      END OF c_edm.

    "! Exposed fields of a structure (table, view, CDS entity).
    "! @parameter iv_structure | DDIC name
    "! @parameter it_rules | ZAGENT_DATA_FLD rows; empty = every field
    "! @raising zcx_agent_data | not a structure, unsupported key, no key
METHODS describe
      IMPORTING iv_structure     TYPE csequence
                it_rules         TYPE zcl_agent_data_catalog=>tt_field_rules OPTIONAL
                iv_require_key   TYPE abap_bool DEFAULT abap_true
      RETURNING VALUE(rt_fields) TYPE tt_fields
      RAISING   zcx_agent_data.

    "! EDM type of one DDIC field; edm_type stays initial when unsupported.
    CLASS-METHODS edm_for
      IMPORTING is_dfies        TYPE dfies
      RETURNING VALUE(rs_field) TYPE ty_field.

  PRIVATE SECTION.
    METHODS ddic_fields
      IMPORTING iv_structure    TYPE csequence
      RETURNING VALUE(rt_dfies) TYPE ddfields
      RAISING   zcx_agent_data.

    METHODS is_exposed
      IMPORTING is_field         TYPE ty_field
                it_rules         TYPE zcl_agent_data_catalog=>tt_field_rules
      RETURNING VALUE(rv_result) TYPE abap_bool.

    "! False only for a table DD02L knows as cross-client (T000).
    METHODS is_client_handled
      IMPORTING iv_structure     TYPE csequence
      RETURNING VALUE(rv_result) TYPE abap_bool.

ENDCLASS.


CLASS zcl_agent_data_fields IMPLEMENTATION.

  METHOD describe.
    DATA(lv_client_handled) = is_client_handled( iv_structure ).
    LOOP AT ddic_fields( iv_structure ) INTO DATA(ls_dfies) WHERE fieldname(1) <> '.'.
      DATA(ls_field) = edm_for( ls_dfies ).
      IF ls_field-edm_type IS INITIAL.
        IF ls_field-is_key = abap_true AND iv_require_key = abap_true.
          RAISE EXCEPTION TYPE zcx_agent_data
            EXPORTING textid = zcx_agent_data=>not_mappable
                      iv_v1  = iv_structure
                      iv_v2  = |key field { ls_dfies-fieldname } has an unsupported type|.
        ENDIF.
        CONTINUE.
      ENDIF.
      IF is_exposed( is_field = ls_field it_rules = it_rules ) = abap_false.
        CONTINUE.
      ENDIF.
      ls_field-is_client = xsdbool( lv_client_handled = abap_true AND ls_dfies-datatype = 'CLNT' ).
      DATA(lv_label) = VALUE #( it_rules[ fieldname = ls_field-fieldname ]-field_label OPTIONAL ).
      IF lv_label IS NOT INITIAL.
        ls_field-label = lv_label.
      ENDIF.
      APPEND ls_field TO rt_fields.
    ENDLOOP.
    IF iv_require_key = abap_true AND NOT line_exists( rt_fields[ is_key = abap_true ] ).
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>not_mappable
                  iv_v1  = iv_structure
                  iv_v2  = `no key fields`.
    ENDIF.
  ENDMETHOD.

  METHOD edm_for.
    rs_field-fieldname = is_dfies-fieldname.
    rs_field-is_key    = is_dfies-keyflag.
    rs_field-rollname  = is_dfies-rollname.
    rs_field-label     = COND #( WHEN is_dfies-scrtext_l IS NOT INITIAL THEN is_dfies-scrtext_l
                                 WHEN is_dfies-fieldtext IS NOT INITIAL THEN is_dfies-fieldtext
                                 ELSE is_dfies-fieldname ).
    CASE is_dfies-inttype.
      WHEN cl_abap_typedescr=>typekind_char OR cl_abap_typedescr=>typekind_num.
        rs_field-edm_type   = c_edm-string.
        rs_field-max_length = is_dfies-leng.
      WHEN cl_abap_typedescr=>typekind_string.
        rs_field-edm_type = c_edm-string.
      WHEN cl_abap_typedescr=>typekind_date.
        rs_field-edm_type = c_edm-datetime.
      WHEN cl_abap_typedescr=>typekind_time.
        rs_field-edm_type = c_edm-time.
      WHEN cl_abap_typedescr=>typekind_int1.
        rs_field-edm_type = c_edm-byte.
      WHEN cl_abap_typedescr=>typekind_int2.
        rs_field-edm_type = c_edm-int16.
      WHEN cl_abap_typedescr=>typekind_int.
        rs_field-edm_type = c_edm-int32.
      WHEN cl_abap_typedescr=>typekind_int8.
        rs_field-edm_type = c_edm-int64.
      WHEN cl_abap_typedescr=>typekind_packed.
        rs_field-edm_type  = c_edm-decimal.
        rs_field-precision = is_dfies-leng.
        rs_field-scale     = is_dfies-decimals.
      WHEN cl_abap_typedescr=>typekind_float.
        rs_field-edm_type = c_edm-double.
      WHEN cl_abap_typedescr=>typekind_hex.
        rs_field-edm_type   = c_edm-binary.
        rs_field-max_length = is_dfies-leng.
      WHEN cl_abap_typedescr=>typekind_xstring.
        rs_field-edm_type = c_edm-binary.
      WHEN OTHERS.
        CLEAR rs_field-edm_type.
    ENDCASE.
  ENDMETHOD.

  METHOD ddic_fields.
    cl_abap_typedescr=>describe_by_name(
      EXPORTING  p_name         = iv_structure
      RECEIVING  p_descr_ref    = DATA(lo_type)
      EXCEPTIONS type_not_found = 1
                 OTHERS         = 2 ).
    IF sy-subrc <> 0 OR lo_type->kind <> cl_abap_typedescr=>kind_struct.
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>not_mappable
                  iv_v1  = iv_structure
                  iv_v2  = `not a DDIC structure`.
    ENDIF.
    CAST cl_abap_structdescr( lo_type )->get_ddic_field_list(
      EXPORTING  p_including_substructres = abap_true
      RECEIVING  p_field_list             = rt_dfies
      EXCEPTIONS not_found                = 1
                 no_ddic_type             = 2
                 OTHERS                   = 3 ).
    IF sy-subrc <> 0.
      RAISE EXCEPTION TYPE zcx_agent_data
        EXPORTING textid = zcx_agent_data=>not_mappable
                  iv_v1  = iv_structure
                  iv_v2  = `no DDIC field list`.
    ENDIF.
  ENDMETHOD.

  METHOD is_exposed.
    IF it_rules IS INITIAL OR is_field-is_key = abap_true.
      rv_result = abap_true.
      RETURN.
    ENDIF.
    rv_result = xsdbool( line_exists( it_rules[ fieldname = is_field-fieldname exposed = abap_true ] ) ).
  ENDMETHOD.

  METHOD is_client_handled.
    DATA lv_name TYPE tabname.
    lv_name = to_upper( iv_structure ).
    SELECT SINGLE clidep FROM dd02l
      WHERE tabname  = @lv_name
        AND as4local = 'A'
      INTO @DATA(lv_clidep).
    rv_result = xsdbool( sy-subrc <> 0 OR lv_clidep IS NOT INITIAL ).
  ENDMETHOD.
ENDCLASS.
